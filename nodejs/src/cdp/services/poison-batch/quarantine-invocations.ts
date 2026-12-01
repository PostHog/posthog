import { Message } from 'node-rdkafka'
import { Counter } from 'prom-client'
import { uncompress } from 'snappy'

import { parseKafkaHeaders } from '~/common/kafka/consumer'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { CyclotronJobInvocation, DEAD_LETTER_QUEUE } from '../../types'
import { HogInvocationResultsService } from '../monitoring/hog-invocation-results.service'
import { QuarantineTracker } from './quarantine-tracker'

const invocationsQuarantined = new Counter({
    name: 'cdp_invocations_quarantined_total',
    help: 'Invocations the dead letter worker gave up on because they crashed it too often. recorded wrote a terminal failure row. unrecorded skipped the invocation without a row, because invocation results are off or the invocation names no team, function or id. failed could not write the row, so the batch fails and is retried.',
    labelNames: ['outcome'],
})

export const QUARANTINED_ERROR_KIND = 'quarantined_after_crashes'

const QUARANTINED_FAILURE = {
    errorKind: QUARANTINED_ERROR_KIND,
    error: 'Processing this invocation failed repeatedly, so it was skipped.',
}

export type QuarantinedInvocation = { invocation: CyclotronJobInvocation; partition: number; offset: number }

export type TerminalOutcome = 'recorded' | 'unrecorded' | 'failed'

export async function recordTerminal(
    rows: HogInvocationResultsService,
    invocation: CyclotronJobInvocation,
    failure: { errorKind: string; error: string }
): Promise<TerminalOutcome> {
    if (
        !Number.isInteger(invocation.teamId) ||
        invocation.teamId <= 0 ||
        invocation.functionId === '' ||
        invocation.id === ''
    ) {
        return 'unrecorded'
    }
    const withGlobals = invocation.state?.globals
        ? { ...invocation, hogFunction: { id: invocation.functionId } }
        : invocation
    let record = await rows.recordTerminalFailure(withGlobals as CyclotronJobInvocation, failure)
    if (record === 'unbuildable') {
        record = await rows.recordTerminalFailure({ ...invocation, state: null }, failure)
    }
    if (record === 'disabled') {
        return 'unrecorded'
    }
    return record === 'recorded' ? 'recorded' : 'failed'
}

export class InvocationQuarantine {
    constructor(
        private workerName: string,
        private rows: HogInvocationResultsService,
        private tracker: QuarantineTracker | null = null
    ) {}

    public async setAside(messages: Message[]): Promise<void> {
        await this.quarantine(
            await Promise.all(
                messages.map(async (message) => ({
                    invocation: await parseQuarantinedInvocation(message),
                    partition: message.partition,
                    offset: message.offset,
                }))
            )
        )
    }

    public async quarantine(quarantined: QuarantinedInvocation[]): Promise<void> {
        const outcomes = await Promise.all(
            quarantined.map(({ invocation }) => recordTerminal(this.rows, invocation, QUARANTINED_FAILURE))
        )

        quarantined.forEach(({ invocation, partition, offset }, i) => {
            invocationsQuarantined.labels(outcomes[i]).inc()
            if (outcomes[i] === 'failed') {
                return
            }
            logger.error('☠️', `${this.workerName} - quarantined an invocation that crashed the worker repeatedly`, {
                functionId: invocation.functionId,
                teamId: invocation.teamId,
                invocationId: invocation.id,
                partition,
                offset,
                errorKind: QUARANTINED_ERROR_KIND,
                recorded: outcomes[i] === 'recorded',
            })
        })
        if (outcomes.includes('failed')) {
            throw new Error('Could not record the terminal failure of a quarantined invocation')
        }

        await this.tracker?.observe(quarantined.map(({ invocation }) => invocation))
    }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

const CLICKHOUSE_DATETIME = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d{1,6})?$/

const withReadableFirstScheduledAt = (state: Record<string, unknown>): Record<string, unknown> => {
    const { firstScheduledAt, ...rest } = state
    if (firstScheduledAt === undefined) {
        return state
    }
    return typeof firstScheduledAt === 'string' && isReadableDateTime(firstScheduledAt) ? state : rest
}

const isReadableDateTime = (value: string): boolean => {
    if (!CLICKHOUSE_DATETIME.test(value)) {
        return false
    }
    const instant = value.slice(0, 19).replace(' ', 'T')
    const parsed = new Date(`${instant}Z`)
    return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 19) === instant
}

export async function parseQuarantinedInvocation(message: Message): Promise<CyclotronJobInvocation> {
    const headers = parseKafkaHeaders(message.headers)
    let payload: unknown = null
    if (message.value) {
        const raw = message.value
        const value = await uncompress(raw).catch(() => raw)
        try {
            payload = parseJSON(value.toString())
        } catch {
            payload = null
        }
    }
    const body = isRecord(payload) ? payload : {}
    return {
        id: typeof body.id === 'string' ? body.id : (message.key?.toString() ?? ''),
        teamId: typeof body.teamId === 'number' ? body.teamId : Number(headers.teamId),
        functionId: typeof body.functionId === 'string' ? body.functionId : (headers.functionId ?? ''),
        parentRunId: typeof body.parentRunId === 'string' ? body.parentRunId : undefined,
        state: isRecord(body.state) ? withReadableFirstScheduledAt(body.state) : null,
        queue: DEAD_LETTER_QUEUE,
        queuePriority: typeof body.queuePriority === 'number' ? body.queuePriority : 0,
        queueSource: 'kafka',
    }
}
