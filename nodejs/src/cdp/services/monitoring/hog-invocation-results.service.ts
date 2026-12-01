import { promisify } from 'node:util'
import { gunzip, gzip } from 'node:zlib'
import { Counter, Gauge } from 'prom-client'

import { HOG_INVOCATION_RESULTS_OUTPUT, HogInvocationResultsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { MessageSizeTooLarge } from '~/common/utils/db/error'
import { safeClickhouseString } from '~/common/utils/db/utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import type { CdpOutput } from '../../cdp-services'
import { HIDDEN_OUTPUT_MESSAGE, hidesInvocationOutput } from '../../read-guarded-internal-events'
import { RerunFilter, RerunFunctionKind, rerunWrapperKindFor } from '../../rerun/rerun-job.types'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
} from '../../types'
import { TRANSACTIONAL_EMAIL_EVENT, hasSensitiveMessageStep } from '../hogflows/hogflow-sensitivity'

const counterHogInvocationResultRowsProduced = new Counter({
    name: 'cdp_hog_invocation_result_rows_produced',
    help: 'Lifecycle rows queued for the hog_invocation_results ClickHouse table.',
    labelNames: ['function_kind', 'status'],
})

const counterHogInvocationResultProduceFailed = new Counter({
    name: 'cdp_hog_invocation_result_produce_failed',
    help: 'Rows that failed to produce to Kafka.',
})

const hogInvocationResultsPendingMessages = new Gauge({
    name: 'cdp_hog_invocation_results_pending_messages',
    help: 'Rows queued waiting to be flushed to Kafka.',
})

export type HogInvocationResultsServiceOutput = HogInvocationResultsOutput | CdpOutput

export type TerminalFailureRecord = 'recorded' | 'disabled' | 'unbuildable' | 'produce_failed'

export type HogInvocationResultStatus = 'running' | 'succeeded' | 'failed' | 'canceled'

export interface HogInvocationResultRow {
    team_id: number
    function_kind: 'hog_function' | 'hog_flow' | 'hog_function_rerun' | 'hog_flow_rerun'
    function_id: string
    invocation_id: string
    parent_run_id: string
    status: HogInvocationResultStatus
    attempts: number
    is_retry: 0 | 1
    scheduled_at: string
    first_scheduled_at: string
    started_at: string | null
    finished_at: string | null
    duration_ms: number | null
    error_kind: string
    error_message: string
    event_uuid: string
    distinct_id: string
    person_id: string
    invocation_globals: string
    version: string
    is_deleted: 0 | 1
}

const isHogFunctionInvocation = (invocation: CyclotronJobInvocation): invocation is CyclotronJobInvocationHogFunction =>
    'hogFunction' in invocation

const isHogFlowInvocation = (invocation: CyclotronJobInvocation): invocation is CyclotronJobInvocationHogFlow =>
    'hogFlow' in invocation

let lastVersionMicros = 0n
const microsecondsSinceEpoch = (): string => {
    const wallMicros = BigInt(Date.now()) * 1000n
    lastVersionMicros = wallMicros > lastVersionMicros ? wallMicros : lastVersionMicros + 1n
    return lastVersionMicros.toString()
}

const isoMicroseconds = (date: Date): string => {
    return date.toISOString().replace('T', ' ').replace('Z', '000')
}

const truncate = (value: string, max: number): string => {
    if (value.length <= max) {
        return value
    }
    return value.slice(0, max)
}

export const classifyError = (error: unknown): { kind: string; message: string } => {
    if (!error) {
        return { kind: '', message: '' }
    }
    const message =
        typeof error === 'string'
            ? error
            : error instanceof Error
              ? error.message || error.name
              : (() => {
                    try {
                        return JSON.stringify(error)
                    } catch {
                        return String(error)
                    }
                })()

    const lower = message.toLowerCase()
    let kind = 'hog_error'
    const http5xxRegex = /\b(?:status(?:\s*code)?|http(?:[/ ]\d)?)\s*[:= ]?\s*5\d{2}\b/
    const http4xxRegex = /\b(?:status(?:\s*code)?|http(?:[/ ]\d)?)\s*[:= ]?\s*4\d{2}\b/
    if (lower.includes('timeout') || lower.includes('timed out')) {
        kind = 'timeout'
    } else if (http5xxRegex.test(lower) || lower.includes('server error')) {
        kind = 'http_5xx'
    } else if (http4xxRegex.test(lower)) {
        kind = 'http_4xx'
    } else if (lower.includes('out of memory') || /\boom\b/.test(lower)) {
        kind = 'oom'
    }

    return { kind, message: truncate(message, 4096) }
}

const extractTriggerFields = (
    invocation: CyclotronJobInvocation
): { event_uuid: string; distinct_id: string; person_id: string } => {
    if (isHogFunctionInvocation(invocation)) {
        const globals = invocation.state.globals
        return {
            event_uuid: globals.event?.uuid ?? '',
            distinct_id: globals.event?.distinct_id ?? '',
            person_id: globals.person?.id ?? '',
        }
    }

    if (isHogFlowInvocation(invocation)) {
        const event = invocation.state?.event
        return {
            event_uuid: event?.uuid ?? '',
            distinct_id: event?.distinct_id ?? '',
            person_id: invocation.state?.personId ?? invocation.person?.id ?? '',
        }
    }

    return { event_uuid: '', distinct_id: '', person_id: '' }
}

const INPUT_KEYS: ReadonlySet<string> = new Set(['inputs'])
const SENSITIVE_KEYS: ReadonlySet<string> = new Set([
    'inputs',
    'variables',
    'vmState',
    'person',
    'groups',
    'send',
    'idempotencyKey',
])
export const SENSITIVE_VARIABLES_OMITTED = 'sensitive_variables_omitted'

const stripKeys = <T>(value: T, keys: ReadonlySet<string>): T => {
    if (value === null || typeof value !== 'object') {
        return value
    }
    if (Array.isArray(value)) {
        return value.map((item) => stripKeys(item, keys)) as unknown as T
    }
    const obj = value as Record<string, unknown>
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(obj)) {
        if (keys.has(k)) {
            continue
        }
        out[k] = stripKeys(v, keys)
    }
    return out as T
}

const sendsSensitiveMessage = (invocation: CyclotronJobInvocationHogFlow): boolean => {
    if (invocation.state?.sensitive === true || invocation.state?.send?.sensitive === true) {
        return true
    }
    if (!Array.isArray(invocation.hogFlow?.actions)) {
        return invocation.state?.event?.event === TRANSACTIONAL_EMAIL_EVENT
    }
    return hasSensitiveMessageStep(invocation.hogFlow)
}

const serializeInvocationGlobals = (invocation: CyclotronJobInvocation): string => {
    if (isHogFunctionInvocation(invocation)) {
        const { groups: _groups, person: _person, ...globals } = invocation.state.globals
        return JSON.stringify(stripKeys(globals, INPUT_KEYS))
    }
    if (isHogFlowInvocation(invocation)) {
        if (sendsSensitiveMessage(invocation)) {
            return JSON.stringify({
                ...stripKeys(invocation.state ?? {}, SENSITIVE_KEYS),
                [SENSITIVE_VARIABLES_OMITTED]: true,
            })
        }
        return JSON.stringify(stripKeys(invocation.state ?? {}, INPUT_KEYS))
    }
    return '{}'
}

const gzipAsync = promisify(gzip)
const gunzipAsync = promisify(gunzip)

const compressInvocationGlobals = async (globalsJson: string): Promise<string> => {
    return (await gzipAsync(globalsJson)).toString('base64')
}

export const decodeInvocationGlobals = async (stored: string): Promise<unknown> => {
    if (stored.startsWith('{')) {
        return parseJSON(stored)
    }
    return parseJSON((await gunzipAsync(Buffer.from(stored, 'base64'))).toString('utf8'))
}

const sumDurationMs = (invocation: CyclotronJobInvocation): number | null => {
    if (!isHogFunctionInvocation(invocation)) {
        return null
    }
    const timings = invocation.state?.timings
    if (!timings || timings.length === 0) {
        return null
    }
    return Math.round(timings.reduce((sum, t) => sum + t.duration_ms, 0))
}

export class HogInvocationResultsService {
    private queuedRows: HogInvocationResultRow[] = []

    constructor(
        private outputs: IngestionOutputs<HogInvocationResultsServiceOutput>,
        private config: { HOG_INVOCATION_RESULTS_ENABLED: boolean }
    ) {}

    private functionIdFor(invocation: CyclotronJobInvocation): string {
        if (isHogFunctionInvocation(invocation)) {
            return invocation.hogFunction.id
        }
        if (isHogFlowInvocation(invocation)) {
            return invocation.hogFlow.id
        }
        return invocation.functionId
    }

    private functionKindFor(invocation: CyclotronJobInvocation): 'hog_function' | 'hog_flow' {
        return isHogFlowInvocation(invocation) ? 'hog_flow' : 'hog_function'
    }

    queueLifecycleRow(
        invocation: CyclotronJobInvocation,
        status: HogInvocationResultStatus,
        opts: {
            error?: unknown
            errorKind?: string
            startedAt?: Date
            finishedAt?: Date
        } = {}
    ): void {
        this.queuePreparedRow(this.prepareLifecycleRow(invocation, status, opts))
    }

    prepareLifecycleRow(
        invocation: CyclotronJobInvocation,
        status: HogInvocationResultStatus,
        opts: {
            error?: unknown
            errorKind?: string
            startedAt?: Date
            finishedAt?: Date
        } = {}
    ): HogInvocationResultRow | null {
        if (!this.config.HOG_INVOCATION_RESULTS_ENABLED) {
            return null
        }
        return this.buildLifecycleRow(invocation, status, opts)
    }

    queuePreparedRow(row: HogInvocationResultRow | null): void {
        if (!row) {
            return
        }
        counterHogInvocationResultRowsProduced.labels(row.function_kind, row.status).inc()
        this.queuedRows.push(row)
        hogInvocationResultsPendingMessages.set(this.queuedRows.length)
    }

    private buildLifecycleRow(
        invocation: CyclotronJobInvocation,
        status: HogInvocationResultStatus,
        opts: {
            error?: unknown
            errorKind?: string
            startedAt?: Date
            finishedAt?: Date
        }
    ): HogInvocationResultRow {
        const now = new Date()
        const trigger = extractTriggerFields(invocation)
        const classified = classifyError(opts.error)
        const errorKind = opts.errorKind ?? classified.kind
        const errorMessage = classified.message
        const startedAt = opts.startedAt ?? (status === 'running' ? now : undefined)
        const finishedAt = opts.finishedAt ?? (status !== 'running' ? now : undefined)
        const durationMs =
            startedAt && finishedAt
                ? Math.max(0, finishedAt.getTime() - startedAt.getTime())
                : sumDurationMs(invocation)
        const rerunAttempts = isHogFunctionInvocation(invocation)
            ? (invocation.state?.rerunAttempts ?? 0)
            : isHogFlowInvocation(invocation)
              ? (invocation.state?.rerunAttempts ?? 0)
              : 0

        let firstScheduledAt = isHogFunctionInvocation(invocation)
            ? invocation.state?.firstScheduledAt
            : isHogFlowInvocation(invocation)
              ? invocation.state?.firstScheduledAt
              : undefined
        const scheduledAtIso = isoMicroseconds(invocation.queueScheduledAt?.toJSDate() ?? now)
        if (status === 'running' && firstScheduledAt === undefined) {
            firstScheduledAt = scheduledAtIso
            if (isHogFunctionInvocation(invocation)) {
                invocation.state.firstScheduledAt = scheduledAtIso
            } else if (isHogFlowInvocation(invocation) && invocation.state) {
                invocation.state.firstScheduledAt = scheduledAtIso
            }
        }

        const row: HogInvocationResultRow = {
            team_id: invocation.teamId,
            function_kind: this.functionKindFor(invocation),
            function_id: this.functionIdFor(invocation),
            invocation_id: invocation.id,
            parent_run_id: invocation.parentRunId ?? '',
            status,
            attempts: rerunAttempts,
            is_retry: rerunAttempts > 0 ? 1 : 0,
            scheduled_at: scheduledAtIso,
            first_scheduled_at: firstScheduledAt ?? scheduledAtIso,
            started_at: startedAt ? isoMicroseconds(startedAt) : null,
            finished_at: finishedAt ? isoMicroseconds(finishedAt) : null,
            duration_ms: durationMs,
            error_kind: errorKind,
            error_message: hidesInvocationOutput(invocation) ? HIDDEN_OUTPUT_MESSAGE : errorMessage,
            event_uuid: trigger.event_uuid,
            distinct_id: trigger.distinct_id,
            person_id: trigger.person_id,
            invocation_globals: serializeInvocationGlobals(invocation),
            version: microsecondsSinceEpoch(),
            is_deleted: 0,
        }

        return row
    }

    async recordTerminalFailureDurably(
        invocation: CyclotronJobInvocation,
        opts: { error?: unknown; errorKind?: string } = {}
    ): Promise<boolean> {
        return (await this.recordTerminalFailure(invocation, opts)) === 'recorded'
    }

    async recordTerminalFailure(
        invocation: CyclotronJobInvocation,
        opts: { error?: unknown; errorKind?: string } = {}
    ): Promise<TerminalFailureRecord> {
        if (!this.config.HOG_INVOCATION_RESULTS_ENABLED) {
            return 'disabled'
        }

        let row: HogInvocationResultRow
        let value: Buffer
        try {
            row = this.buildLifecycleRow(invocation, 'failed', opts)
            value = await this.encodeRow(row)
        } catch (error) {
            this.reportTerminalFailureError(invocation, error)
            return 'unbuildable'
        }
        try {
            await this.produceEncodedRow(row, value)
        } catch (error) {
            this.reportTerminalFailureError(invocation, error)
            return error instanceof MessageSizeTooLarge ? 'unbuildable' : 'produce_failed'
        }
        counterHogInvocationResultRowsProduced.labels(row.function_kind, row.status).inc()
        return 'recorded'
    }

    private reportTerminalFailureError(invocation: CyclotronJobInvocation, error: unknown): void {
        counterHogInvocationResultProduceFailed.inc()
        logger.error('⚠️', `failed to durably record terminal failure: ${error}`, {
            error: String(error),
            invocation_id: invocation.id,
        })
        captureException(error)
    }

    private async encodeRow(row: HogInvocationResultRow): Promise<Buffer> {
        return Buffer.from(
            safeClickhouseString(
                JSON.stringify({
                    ...row,
                    invocation_globals: await compressInvocationGlobals(row.invocation_globals),
                })
            )
        )
    }

    private async produceEncodedRow(row: HogInvocationResultRow, value: Buffer): Promise<void> {
        await this.outputs.produce(HOG_INVOCATION_RESULTS_OUTPUT, {
            key: Buffer.from(row.invocation_id),
            value,
        })
    }

    queueRerunWrapperRow(args: {
        teamId: number
        parentFunctionKind: RerunFunctionKind
        functionId: string
        rerunJobId: string
        status: 'running' | 'succeeded' | 'failed'
        pagesProcessed: number
        filter: RerunFilter
        scheduledAt: Date
        startedAt?: Date
        finishedAt?: Date
        error?: unknown
    }): void {
        if (!this.config.HOG_INVOCATION_RESULTS_ENABLED) {
            return
        }

        const { kind: errorKind, message: errorMessage } = classifyError(args.error)
        const durationMs =
            args.startedAt && args.finishedAt ? Math.max(0, args.finishedAt.getTime() - args.startedAt.getTime()) : null

        const scheduledAtIso = isoMicroseconds(args.scheduledAt)
        const row: HogInvocationResultRow = {
            team_id: args.teamId,
            function_kind: rerunWrapperKindFor(args.parentFunctionKind),
            function_id: args.functionId,
            invocation_id: args.rerunJobId,
            parent_run_id: '',
            status: args.status,
            attempts: args.pagesProcessed,
            is_retry: 0,
            scheduled_at: scheduledAtIso,
            first_scheduled_at: scheduledAtIso,
            started_at: args.startedAt ? isoMicroseconds(args.startedAt) : null,
            finished_at: args.finishedAt ? isoMicroseconds(args.finishedAt) : null,
            duration_ms: durationMs,
            error_kind: errorKind,
            error_message: errorMessage,
            event_uuid: '',
            distinct_id: '',
            person_id: '',
            invocation_globals: JSON.stringify(args.filter),
            version: microsecondsSinceEpoch(),
            is_deleted: 0,
        }

        counterHogInvocationResultRowsProduced.labels(row.function_kind, row.status).inc()
        this.queuedRows.push(row)
        hogInvocationResultsPendingMessages.set(this.queuedRows.length)
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        if (!this.config.HOG_INVOCATION_RESULTS_ENABLED) {
            return
        }

        for (const result of results) {
            if (!(result.finished || result.error)) {
                continue
            }

            const status: HogInvocationResultStatus = result.error
                ? 'failed'
                : result.canceled
                  ? 'canceled'
                  : 'succeeded'
            this.queueLifecycleRow(result.invocation, status, { error: result.error })
        }
    }

    dropQueuedRowsFor(invocationIds: string[]): void {
        if (invocationIds.length === 0) {
            return
        }
        const drop = new Set(invocationIds)
        this.queuedRows = this.queuedRows.filter((r) => !drop.has(r.invocation_id))
        hogInvocationResultsPendingMessages.set(this.queuedRows.length)
    }

    async stop(): Promise<void> {
        return Promise.resolve()
    }

    async flush(): Promise<void> {
        const { produced } = await this.handOffQueuedRows()
        await produced
    }

    async handOffQueuedRows(): Promise<{ produced: Promise<void> }> {
        if (this.queuedRows.length === 0) {
            return { produced: Promise.resolve() }
        }

        const rows = this.queuedRows
        this.queuedRows = []
        hogInvocationResultsPendingMessages.set(0)

        const encoded = await Promise.all(
            rows.map((row) =>
                this.encodeRow(row).catch((error) => {
                    this.onRowProduceFailed(row, error)
                    return null
                })
            )
        )
        const produced = Promise.all(
            rows.flatMap((row, i) => {
                const value = encoded[i]
                return value
                    ? [this.produceEncodedRow(row, value).catch((error) => this.onRowProduceFailed(row, error))]
                    : []
            })
        ).then(() => undefined)
        return { produced }
    }

    private onRowProduceFailed(row: HogInvocationResultRow, error: unknown): void {
        counterHogInvocationResultProduceFailed.inc()
        logger.error('⚠️', `failed to produce hog invocation result: ${error}`, {
            error: String(error),
            invocation_id: row.invocation_id,
        })
        captureException(error)
    }
}
