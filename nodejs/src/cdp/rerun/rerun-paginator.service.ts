import { ClickHouseClient } from '@clickhouse/client'
import { DateTime } from 'luxon'
import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { HogFunctionInvocationGlobalsSchema } from '../schema/cyclotron'
import { CyclotronJobConflictError } from '../services/cyclotron-v2'
import { createHogFlowInvocation } from '../services/hogflows/hogflow-executor.service'
import { HogFlowManagerService } from '../services/hogflows/hogflow-manager.service'
import { CyclotronJobQueuePostgresV2 } from '../services/job-queue/job-queue-postgres-v2'
import { JobQueue } from '../services/job-queue/job-queue.interface'
import { HogFunctionManagerService } from '../services/managers/hog-function-manager.service'
import { HogFunctionMonitoringService } from '../services/monitoring/hog-function-monitoring.service'
import {
    HogInvocationResultsService,
    SENSITIVE_VARIABLES_OMITTED,
    decodeInvocationGlobals,
} from '../services/monitoring/hog-invocation-results.service'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    HogFunctionFilterGlobals,
    HogFunctionInvocationGlobalsWithInputs,
    RERUNNABLE_HOG_FUNCTION_TYPES,
} from '../types'
import { convertToHogFunctionFilterGlobal } from '../utils/hog-function-filtering'
import {
    RERUN_MAX_CONSECUTIVE_PAGE_ERRORS,
    RERUN_PAGE_SIZE,
    RerunFunctionKind,
    RerunJobProgress,
    RerunJobState,
    RerunPagingMode,
} from './rerun-job.types'

const counterRerunPageProcessed = new Counter({
    name: 'cdp_hog_invocation_rerun_pages_processed_total',
    help: 'Rerun paginator pages processed, by function kind and outcome.',
    labelNames: ['function_kind', 'outcome'],
})

const counterRerunInvocationsQueued = new Counter({
    name: 'cdp_hog_invocation_rerun_queued_total',
    help: 'Reruned invocations queued onto cyclotron, by function kind.',
    labelNames: ['function_kind'],
})

const counterRerunInvocationsSkipped = new Counter({
    name: 'cdp_hog_invocation_rerun_skipped_total',
    help: 'Invocations matched by rerun filters but skipped (over max_attempts, missing function, malformed payload).',
    labelNames: ['function_kind', 'reason'],
})

const toClickhouseDateTime = (value: string): string => {
    if (!value) {
        return value
    }
    if (!value.includes('T')) {
        return value
    }
    return value
        .replace('T', ' ')
        .replace(/Z$/, '')
        .replace(/([+-]\d{2}):?(\d{2})$/, '')
}

interface Paging {
    keyColumn: 'first_scheduled_at' | 'scheduled_at'
    orderColumn: 'run_first_scheduled_at' | 'last_scheduled_at'
    cursorTime: (row: InvocationRow) => string
}

const PAGING: Record<RerunPagingMode, Paging> = {
    run_start: {
        keyColumn: 'first_scheduled_at',
        orderColumn: 'run_first_scheduled_at',
        cursorTime: (row) => row.run_first_scheduled_at,
    },
    last_row: {
        keyColumn: 'scheduled_at',
        orderColumn: 'last_scheduled_at',
        cursorTime: (row) => row.last_scheduled_at,
    },
}

const pagingFor = (state: RerunJobState): Paging => PAGING[state.paging ?? 'last_row']

interface InvocationRow {
    invocation_id: string
    parent_run_id: string
    latest_attempts: number
    last_scheduled_at: string
    run_first_scheduled_at: string
    invocation_globals: string
}

export interface PageOutcome {
    state: RerunJobState
}

export interface RerunJobQueues {
    hog_function: JobQueue
    hog_flow: CyclotronJobQueuePostgresV2
}

export interface RerunJobContext {
    jobId: string
    createdAt: DateTime
}

export class RerunPaginatorService {
    constructor(
        private clickhouse: ClickHouseClient,
        private hogFunctionManager: HogFunctionManagerService,
        private hogFlowManager: HogFlowManagerService,
        private invocationResultsRowsService: HogInvocationResultsService,
        private jobQueues: RerunJobQueues,
        private monitoringService: HogFunctionMonitoringService,
        private maxCount: number
    ) {}

    async processPage(teamId: number, state: RerunJobState, context: RerunJobContext): Promise<PageOutcome> {
        const { function_kind, function_id, progress } = state

        try {
            const idPages = this.splitInvocationIds(state)
            const rows = await this.fetchPage(teamId, state, idPages?.page)

            const remainingBudget = this.remainingBudget(state)
            const toProcess = rows.slice(0, remainingBudget)

            const staleStatusIds = await this.fetchStaleStatusInvocationIds(
                teamId,
                function_kind,
                function_id,
                toProcess.map((row) => row.invocation_id),
                this.requestedStatus(state)
            )

            const { queued, skipped, queuedInvocations } = await this.rehydrateBatch(
                teamId,
                state,
                toProcess,
                staleStatusIds
            )

            let conflictSkipped = 0
            if (queuedInvocations.length > 0) {
                let invocationsToEnqueue = queuedInvocations
                if (function_kind === 'hog_flow') {
                    try {
                        await this.jobQueues.hog_flow.queueInvocations(invocationsToEnqueue, {
                            overwriteExisting: true,
                        })
                    } catch (e) {
                        if (!(e instanceof CyclotronJobConflictError)) {
                            throw e
                        }
                        const raw = e.conflictingIds
                        const conflictingIds = new Set(Array.isArray(raw) ? raw : [raw])
                        logger.warn('Rerun skipping invocations that are still in-flight', {
                            rerun_function_kind: function_kind,
                            rerun_function_id: function_id,
                            conflicting_invocation_ids: Array.from(conflictingIds),
                        })
                        conflictSkipped = conflictingIds.size
                        for (let i = 0; i < conflictSkipped; i++) {
                            counterRerunInvocationsSkipped.labels(function_kind, 'still_in_flight').inc()
                        }
                        invocationsToEnqueue = queuedInvocations.filter((i) => !conflictingIds.has(i.id))
                        this.invocationResultsRowsService.dropQueuedRowsFor(Array.from(conflictingIds))
                    }
                } else {
                    const runningIds = await this.fetchRunningInvocationIds(
                        teamId,
                        function_kind,
                        function_id,
                        invocationsToEnqueue.map((i) => i.id)
                    )
                    if (runningIds.size > 0) {
                        logger.warn('Rerun skipping hog invocations that are still in-flight', {
                            rerun_function_kind: function_kind,
                            rerun_function_id: function_id,
                            conflicting_invocation_ids: Array.from(runningIds),
                        })
                        conflictSkipped = runningIds.size
                        for (let i = 0; i < conflictSkipped; i++) {
                            counterRerunInvocationsSkipped.labels(function_kind, 'still_in_flight_hog').inc()
                        }
                        invocationsToEnqueue = queuedInvocations.filter((i) => !runningIds.has(i.id))
                        this.invocationResultsRowsService.dropQueuedRowsFor(Array.from(runningIds))
                    }
                    if (invocationsToEnqueue.length > 0) {
                        await this.jobQueues.hog_function.queueInvocations(invocationsToEnqueue)
                    }
                }
                await this.invocationResultsRowsService.flush()
                counterRerunInvocationsQueued.labels(function_kind).inc(invocationsToEnqueue.length)

                const now = DateTime.now()
                this.monitoringService.queueLogs(
                    invocationsToEnqueue.map((inv) => ({
                        team_id: teamId,
                        log_source: function_kind,
                        log_source_id: function_id,
                        instance_id: inv.id,
                        timestamp: now,
                        level: 'debug',
                        message: `Re-queued by re-run job ${context.jobId}.`,
                    })),
                    function_kind
                )
            }

            const nextProgress: RerunJobProgress = {
                queued: progress.queued + queued - conflictSkipped,
                skipped: progress.skipped + skipped + conflictSkipped,
                cursor: idPages ? null : this.advanceCursor(state, toProcess),
                done: this.isDone(state, rows.length, toProcess.length, idPages?.rest),
                last_error: undefined,
                pages_processed: (progress.pages_processed ?? 0) + 1,
            }

            counterRerunPageProcessed.labels(function_kind, rows.length === 0 ? 'empty' : 'ok').inc()

            const nextState: RerunJobState = {
                ...state,
                request: idPages
                    ? { ...state.request, filter: { ...state.request.filter, invocation_ids: idPages.rest } }
                    : state.request,
                progress: nextProgress,
            }
            await this.writeWrapperUpdate(teamId, nextState, context, nextProgress, undefined).catch((writeErr) => {
                logger.warn('Rerun paginator could not write the wrapper progress row', {
                    rerun_function_kind: function_kind,
                    rerun_function_id: function_id,
                    error: writeErr instanceof Error ? writeErr.message : String(writeErr),
                })
            })

            return { state: nextState }
        } catch (err) {
            const errMessage = err instanceof Error ? err.message : String(err)
            logger.error('Rerun paginator page failed', {
                rerun_function_kind: function_kind,
                rerun_function_id: function_id,
                error: errMessage,
            })
            counterRerunPageProcessed.labels(function_kind, 'error').inc()

            const consecutiveErrors = (progress.consecutive_errors ?? 0) + 1
            if (consecutiveErrors >= RERUN_MAX_CONSECUTIVE_PAGE_ERRORS) {
                throw err
            }

            const errorProgress = { ...progress, last_error: errMessage, consecutive_errors: consecutiveErrors }
            await this.writeWrapperUpdate(teamId, state, context, errorProgress, err)
            return { state: { ...state, progress: errorProgress } }
        }
    }

    async writeWrapperUpdate(
        teamId: number,
        state: RerunJobState,
        context: RerunJobContext,
        nextProgress: RerunJobProgress,
        pageError: unknown | undefined
    ): Promise<void> {
        const status: 'running' | 'succeeded' | 'failed' = nextProgress.done ? 'succeeded' : 'running'
        const now = new Date()
        this.invocationResultsRowsService.queueRerunWrapperRow({
            teamId,
            parentFunctionKind: state.function_kind,
            functionId: state.function_id,
            rerunJobId: context.jobId,
            status,
            pagesProcessed: nextProgress.pages_processed ?? 0,
            filter: state.request.filter,
            scheduledAt: context.createdAt.toJSDate(),
            startedAt: context.createdAt.toJSDate(),
            finishedAt: status !== 'running' ? now : undefined,
            error: pageError,
        })

        const pageErrorMessage = pageError ? (pageError instanceof Error ? pageError.message : String(pageError)) : null
        const message = nextProgress.done
            ? `Re-run finished. queued=${nextProgress.queued} skipped=${nextProgress.skipped}`
            : pageErrorMessage
              ? `Re-run page failed: ${pageErrorMessage}. Worker will retry.`
              : `Re-run page done. queued=${nextProgress.queued} skipped=${nextProgress.skipped} ${
                    state.request.filter.invocation_ids?.length && !nextProgress.cursor
                        ? `ids_left=${state.request.filter.invocation_ids.length}`
                        : `cursor=${
                              nextProgress.cursor
                                  ? `${nextProgress.cursor.scheduled_at}/${nextProgress.cursor.invocation_id}`
                                  : 'end'
                          }`
                }`

        this.monitoringService.queueLogs(
            [
                {
                    team_id: teamId,
                    log_source: state.function_kind,
                    log_source_id: state.function_id,
                    instance_id: context.jobId,
                    timestamp: DateTime.fromJSDate(now),
                    level: pageErrorMessage ? 'warn' : nextProgress.done ? 'info' : 'info',
                    message,
                },
            ],
            state.function_kind
        )

        await Promise.all([this.invocationResultsRowsService.flush(), this.monitoringService.flush()])
    }

    async writeWrapperFailure(
        teamId: number,
        state: RerunJobState,
        context: RerunJobContext,
        error: unknown
    ): Promise<void> {
        const errMessage = error instanceof Error ? error.message : String(error)
        const now = new Date()
        this.invocationResultsRowsService.queueRerunWrapperRow({
            teamId,
            parentFunctionKind: state.function_kind,
            functionId: state.function_id,
            rerunJobId: context.jobId,
            status: 'failed',
            pagesProcessed: state.progress.pages_processed ?? 0,
            filter: state.request.filter,
            scheduledAt: context.createdAt.toJSDate(),
            startedAt: context.createdAt.toJSDate(),
            finishedAt: now,
            error,
        })

        this.monitoringService.queueLogs(
            [
                {
                    team_id: teamId,
                    log_source: state.function_kind,
                    log_source_id: state.function_id,
                    instance_id: context.jobId,
                    timestamp: DateTime.fromJSDate(now),
                    level: 'error',
                    message: `Re-run aborted: ${errMessage}`,
                },
            ],
            state.function_kind
        )

        await Promise.all([this.invocationResultsRowsService.flush(), this.monitoringService.flush()])
    }

    private remainingBudget(state: RerunJobState): number {
        const cap = Math.min(state.request.filter.max_count ?? this.maxCount, this.maxCount)
        return Math.max(0, cap - state.progress.queued - state.progress.skipped)
    }

    private isDone(
        state: RerunJobState,
        fetchedCount: number,
        processedCount: number,
        idsLeft: string[] | undefined
    ): boolean {
        const budgetSpent = this.remainingBudget(state) <= processedCount
        const noMorePages = idsLeft ? idsLeft.length === 0 : fetchedCount < RERUN_PAGE_SIZE
        return budgetSpent || noMorePages
    }

    private splitInvocationIds(state: RerunJobState): { page: string[]; rest: string[] } | undefined {
        const ids = state.request.filter.invocation_ids
        if (!ids?.length || state.progress.cursor) {
            return undefined
        }
        const uniqueIds = [...new Set(ids)]
        return { page: uniqueIds.slice(0, RERUN_PAGE_SIZE), rest: uniqueIds.slice(RERUN_PAGE_SIZE) }
    }

    private advanceCursor(state: RerunJobState, processed: InvocationRow[]): RerunJobState['progress']['cursor'] {
        if (processed.length === 0) {
            return null
        }
        const last = processed[processed.length - 1]
        return { scheduled_at: pagingFor(state).cursorTime(last), invocation_id: last.invocation_id }
    }

    private async fetchRunningInvocationIds(
        teamId: number,
        functionKind: RerunFunctionKind,
        functionId: string,
        invocationIds: string[]
    ): Promise<Set<string>> {
        if (invocationIds.length === 0) {
            return new Set()
        }
        const result = await this.clickhouse.query({
            query: `/* team_id:${teamId} query_type:hog_invocation_rerun_inflight */
                SELECT invocation_id
                FROM hog_invocation_results
                WHERE team_id = {team_id:Int64}
                  AND function_kind = {function_kind:String}
                  AND function_id = {function_id:String}
                  AND invocation_id IN {invocation_ids:Array(String)}
                GROUP BY invocation_id
                HAVING argMax(is_deleted, version) = 0
                   AND argMax(status, version) = 'running'`,
            query_params: {
                team_id: teamId,
                function_kind: functionKind,
                function_id: functionId,
                invocation_ids: invocationIds,
            },
            format: 'JSONEachRow',
        })
        const rows = (await result.json()) as { invocation_id: string }[]
        return new Set(rows.map((r) => r.invocation_id))
    }

    private requestedStatus(state: RerunJobState): string[] {
        const status = state.request.filter.status
        return status?.length ? status : ['failed']
    }

    private async fetchStaleStatusInvocationIds(
        teamId: number,
        functionKind: RerunFunctionKind,
        functionId: string,
        invocationIds: string[],
        requestedStatus: string[]
    ): Promise<Set<string>> {
        if (invocationIds.length === 0) {
            return new Set()
        }
        const result = await this.clickhouse.query({
            query: `/* team_id:${teamId} query_type:hog_invocation_rerun_stale_status */
                SELECT invocation_id
                FROM hog_invocation_results
                WHERE team_id = {team_id:Int64}
                  AND function_kind = {function_kind:String}
                  AND function_id = {function_id:String}
                  AND invocation_id IN {invocation_ids:Array(String)}
                GROUP BY invocation_id
                HAVING argMax(is_deleted, version) = 1
                    OR argMax(status, version) NOT IN {requested_status:Array(String)}`,
            query_params: {
                team_id: teamId,
                function_kind: functionKind,
                function_id: functionId,
                invocation_ids: invocationIds,
                requested_status: requestedStatus,
            },
            format: 'JSONEachRow',
        })
        const rows = (await result.json()) as { invocation_id: string }[]
        return new Set(rows.map((r) => r.invocation_id))
    }

    private async fetchPage(
        teamId: number,
        state: RerunJobState,
        idsForPage: string[] | undefined
    ): Promise<InvocationRow[]> {
        const filter = state.request.filter
        const requestedStatus = this.requestedStatus(state)
        const windowStart = toClickhouseDateTime(filter.window_start)
        const windowEnd = toClickhouseDateTime(filter.window_end)
        const cursorScheduledAt = state.progress.cursor?.scheduled_at
            ? toClickhouseDateTime(state.progress.cursor.scheduled_at)
            : ''

        const { keyColumn, orderColumn } = pagingFor(state)

        const cursor = state.progress.cursor
        const cursorClause =
            cursor && cursor.scheduled_at
                ? `   AND (${keyColumn}, invocation_id) < ({cursor_scheduled_at:DateTime64(6, 'UTC')}, {cursor_invocation_id:String})`
                : ''
        const errorKindClause = filter.error_kind?.length
            ? 'AND argMax(error_kind, version) IN {error_kind:Array(String)}'
            : ''
        const errorMessageClause = filter.error_message_contains
            ? 'AND positionCaseInsensitive(argMax(error_message, version), {error_message_contains:String}) > 0'
            : ''
        const maxAttemptsClause =
            filter.max_attempts !== undefined ? 'AND argMax(attempts, version) < {max_attempts:UInt8}' : ''
        const invocationIds = idsForPage ?? filter.invocation_ids ?? []
        const invocationIdsClause = invocationIds.length ? 'AND invocation_id IN {invocation_ids:Array(String)}' : ''

        const result = await this.clickhouse.query({
            query: `/* team_id:${teamId} query_type:hog_invocation_rerun_page */
                SELECT
                    invocation_id,
                    argMax(parent_run_id, version)         AS parent_run_id,
                    -- NOT aliased 'attempts': that would shadow the raw column, and the
                    -- max_attempts HAVING below (argMax(attempts, version) < …) would then
                    -- resolve 'attempts' to this alias — an aggregate inside an aggregate,
                    -- which ClickHouse rejects. Any caller setting max_attempts (the poison-
                    -- pill autodrain always does) would fail every page. Keep the names distinct.
                    argMax(attempts, version)              AS latest_attempts,
                    argMax(invocation_globals, version)    AS invocation_globals,
                    -- Not aliased 'first_scheduled_at': the alias would replace the raw column in the WHERE.
                    argMax(first_scheduled_at, version)    AS run_first_scheduled_at,
                    max(scheduled_at)                      AS last_scheduled_at
                FROM hog_invocation_results
                WHERE team_id = {team_id:Int64}
                  AND function_kind = {function_kind:String}
                  AND function_id = {function_id:String}
                  AND ${keyColumn} >= {window_start:DateTime64(6, 'UTC')}
                  AND ${keyColumn} <  {window_end:DateTime64(6, 'UTC')}
                  ${invocationIdsClause}
                ${cursorClause}
                GROUP BY invocation_id
                HAVING argMax(is_deleted, version) = 0
                   AND argMax(status, version) IN {status:Array(String)}
                   ${errorKindClause}
                   ${errorMessageClause}
                   ${maxAttemptsClause}
                ORDER BY ${orderColumn} DESC, invocation_id DESC
                LIMIT {limit:UInt32}`,
            query_params: {
                team_id: teamId,
                function_kind: state.function_kind,
                function_id: state.function_id,
                window_start: windowStart,
                window_end: windowEnd,
                status: requestedStatus,
                error_kind: filter.error_kind ?? [],
                error_message_contains: filter.error_message_contains ?? '',
                max_attempts: filter.max_attempts ?? 255,
                invocation_ids: invocationIds,
                cursor_scheduled_at: cursorScheduledAt,
                cursor_invocation_id: cursor?.invocation_id ?? '',
                limit: RERUN_PAGE_SIZE,
            },
            format: 'JSONEachRow',
        })

        return (await result.json()) as InvocationRow[]
    }

    private async rehydrateBatch(
        teamId: number,
        state: RerunJobState,
        rows: InvocationRow[],
        staleStatusIds: Set<string>
    ): Promise<{ queued: number; skipped: number; queuedInvocations: CyclotronJobInvocation[] }> {
        const maxAttempts = state.request.filter.max_attempts

        const rehydrated = await Promise.all(
            rows.map(async (row): Promise<CyclotronJobInvocation | null> => {
                if (staleStatusIds.has(row.invocation_id)) {
                    counterRerunInvocationsSkipped.labels(state.function_kind, 'stale_status').inc()
                    return null
                }
                if (maxAttempts !== undefined && row.latest_attempts >= maxAttempts) {
                    counterRerunInvocationsSkipped.labels(state.function_kind, 'over_max_attempts').inc()
                    return null
                }
                try {
                    const invocation = await this.rehydrateInvocation(
                        teamId,
                        state.function_kind,
                        state.function_id,
                        row,
                        state.request.replay_code_sends === true
                    )
                    if (!invocation) {
                        counterRerunInvocationsSkipped.labels(state.function_kind, 'rehydrate_failed').inc()
                    }
                    return invocation
                } catch (e) {
                    logger.error('Rerun failed to rehydrate invocation', {
                        error: e instanceof Error ? e.message : String(e),
                        invocation_id: row.invocation_id,
                    })
                    counterRerunInvocationsSkipped.labels(state.function_kind, 'exception').inc()
                    return null
                }
            })
        )

        const queuedInvocations: CyclotronJobInvocation[] = []
        for (const invocation of rehydrated) {
            if (!invocation) {
                continue
            }
            this.invocationResultsRowsService.queueLifecycleRow(invocation, 'running')
            queuedInvocations.push(invocation)
        }

        return {
            queued: queuedInvocations.length,
            skipped: rows.length - queuedInvocations.length,
            queuedInvocations,
        }
    }

    private async rehydrateInvocation(
        teamId: number,
        functionKind: RerunFunctionKind,
        functionId: string,
        row: InvocationRow,
        replayCodeSends: boolean
    ): Promise<CyclotronJobInvocation | null> {
        let parsedGlobals: unknown
        try {
            parsedGlobals = await decodeInvocationGlobals(row.invocation_globals)
        } catch {
            return null
        }

        if (functionKind === 'hog_function') {
            const hogFunction = await this.hogFunctionManager.getHogFunction(functionId)
            if (!hogFunction || hogFunction.team_id !== teamId) {
                return null
            }

            if (!RERUNNABLE_HOG_FUNCTION_TYPES.has(hogFunction.type)) {
                logger.warn('⚠️', 'Skipping rerun of invocation with non-rerunnable function type', {
                    functionId,
                    teamId,
                    type: hogFunction.type,
                    invocation_id: row.invocation_id,
                })
                return null
            }

            const parsed = HogFunctionInvocationGlobalsSchema.safeParse(parsedGlobals)
            if (!parsed.success) {
                logger.warn('⚠️', 'Skipping rerun of invocation with malformed persisted globals', {
                    functionId,
                    teamId,
                    invocation_id: row.invocation_id,
                    issues: parsed.error.issues.map((issue) => issue.path.join('.')),
                })
                return null
            }
            const persistedGlobals = parsedGlobals as HogFunctionInvocationGlobalsWithInputs

            const invocation: CyclotronJobInvocationHogFunction = {
                id: row.invocation_id,
                state: {
                    globals: persistedGlobals,
                    timings: [],
                    attempts: 0,
                    rerunAttempts: (row.latest_attempts || 0) + 1,
                    firstScheduledAt: row.run_first_scheduled_at,
                },
                teamId,
                functionId,
                parentRunId: row.parent_run_id || null,
                hogFunction,
                queue: 'hog',
                queuePriority: 0,
            }
            return invocation
        }

        if (functionKind === 'hog_flow') {
            const hogFlow = await this.hogFlowManager.getHogFlow(functionId)
            if (!hogFlow || hogFlow.team_id !== teamId) {
                return null
            }
            const persistedState = parsedGlobals as Record<string, any>
            if (persistedState[SENSITIVE_VARIABLES_OMITTED]) {
                logger.warn('⚠️', 'Skipping rerun of a sensitive message whose data was not stored', {
                    functionId,
                    teamId,
                    invocation_id: row.invocation_id,
                })
                this.monitoringService.queueLogs(
                    [
                        {
                            team_id: teamId,
                            log_source: 'hog_flow',
                            log_source_id: functionId,
                            instance_id: row.invocation_id,
                            timestamp: DateTime.now(),
                            level: 'warn',
                            message:
                                "Not re-run: this run's message is sensitive, so its content wasn't stored and can't be sent again.",
                        },
                    ],
                    'hog_flow'
                )
                return null
            }
            if (persistedState.send && !replayCodeSends) {
                logger.warn('⚠️', 'Skipping rerun of an email sent from code while code sends are off', {
                    functionId,
                    teamId,
                    invocation_id: row.invocation_id,
                })
                return null
            }
            const eventForFilter = persistedState.event ?? {}
            const filterGlobals: HogFunctionFilterGlobals = convertToHogFunctionFilterGlobal({
                event: eventForFilter,
                person: undefined,
                groups: {},
                variables: persistedState.variables ?? {},
            } as any)

            const invocation: CyclotronJobInvocationHogFlow = createHogFlowInvocation(
                {
                    project: { id: teamId, name: '', url: '' },
                    event: eventForFilter,
                    person: undefined,
                    groups: {},
                    variables: persistedState.variables ?? {},
                    source: { name: '', url: '' },
                } as any,
                hogFlow,
                filterGlobals
            )
            const {
                hogFunctionState: _stripped,
                awaitingResume: _awaitingResume,
                resumeResult: _resumeResult,
                cohortLookupAttempts: _cohortLookupAttempts,
                cohortLookupFailed: _cohortLookupFailed,
                renderTimeoutAttempts: _renderTimeoutAttempts,
                sandboxEmail,
                sandboxEmailRetries: _sandboxEmailRetries,
                ...resumableCurrentAction
            } = persistedState.currentAction ?? {}
            const restoredCurrentAction =
                sandboxEmail?.outcome === 'accepted'
                    ? { ...resumableCurrentAction, sandboxEmail }
                    : resumableCurrentAction

            invocation.id = row.invocation_id
            invocation.parentRunId = row.parent_run_id || null
            invocation.state = {
                ...invocation.state!,
                event: eventForFilter,
                actionStepCount: persistedState.actionStepCount ?? 0,
                customerTaskIdempotencyVersion: persistedState.customerTaskIdempotencyVersion,
                variables: persistedState.variables ?? {},
                currentAction: persistedState.currentAction
                    ? (restoredCurrentAction as CyclotronJobInvocationHogFlow['state']['currentAction'])
                    : undefined,
                personId: persistedState.personId,
                messageOptOuts: persistedState.messageOptOuts,
                send: persistedState.send,
                senderKind: persistedState.senderKind,
                rerunAttempts: (row.latest_attempts || 0) + 1,
                firstScheduledAt: row.run_first_scheduled_at,
            }
            return invocation
        }

        return null
    }
}
