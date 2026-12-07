import { Message } from 'node-rdkafka'

import {
    AppMetricsOutput,
    DLQ_OUTPUT,
    DlqOutput,
    INGESTION_WARNINGS_OUTPUT,
    IngestionWarningsOutput,
} from '~/common/outputs'
import { UsageRecordBatch } from '~/common/usage-ingestion/usage-record-batch'
import { DependencyUnavailableError, MessageSizeTooLarge } from '~/common/utils/db/error'
import { isDevEnv } from '~/common/utils/env-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { PipelineResult, isDlqResult, isDropResult, isOkResult } from '~/ingestion/framework/results'
import { createTestMessage } from '~/tests/helpers/kafka-message'
import { createMockIngestionOutputs } from '~/tests/helpers/mock-ingestion-outputs'
import { createTestTeam } from '~/tests/helpers/team'

import { createDropQuotaLimitedStep } from './drop-quota-limited-step'
import { FLAGGED_LABELS_HEADER, createEmitFlaggedLabelsStep } from './emit-flagged-labels-step'
import { recordMetricsIngested } from './ingestion-otel-metrics'
import { metricMessageDlqCounter, metricMessageDroppedCounter } from './metrics'
import { MetricsUsageAccumulator } from './metrics-usage'
import { emitMetricsUsage } from './metrics-usage-steps'
import { DEFAULT_METRICS_RETENTION_DAYS, METRICS_OUTPUT, MetricsOutput } from './outputs/outputs'
import { createParseMetricsHeadersStep } from './parse-metrics-headers-step'
import { createProduceMetricsStep } from './produce-metrics-step'
import { createRateLimitMetricsStep } from './rate-limit-metrics-step'
import { createResolveMetricsTeamStep } from './resolve-metrics-team-step'

jest.mock('~/common/utils/logger', () => ({
    logger: { debug: jest.fn(), info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}))
jest.mock('~/common/utils/env-utils', () => ({
    ...jest.requireActual('~/common/utils/env-utils'),
    isDevEnv: jest.fn().mockReturnValue(false),
}))
jest.mock('./ingestion-otel-metrics', () => ({ recordMetricsIngested: jest.fn() }))

function toHeaders(headers: Record<string, string>): Message['headers'] {
    return Object.entries(headers).map(([key, value]) => ({ [key]: Buffer.from(value) }))
}

async function counterValue(
    counter: typeof metricMessageDroppedCounter,
    labels: { reason: string; team_id: string }
): Promise<number> {
    const { values } = await counter.get()
    const match = values.find((v) => v.labels.reason === labels.reason && v.labels.team_id === labels.team_id)
    return match?.value ?? 0
}

function expectDrop(result: PipelineResult<unknown>, reason: string): void {
    expect(isDropResult(result)).toBe(true)
    if (isDropResult(result)) {
        expect(result.reason).toBe(reason)
    }
}

describe('metrics ingestion steps', () => {
    let usage: MetricsUsageAccumulator

    beforeEach(() => {
        jest.clearAllMocks()
        metricMessageDroppedCounter.reset()
        metricMessageDlqCounter.reset()
        usage = new MetricsUsageAccumulator()
    })

    describe('parseMetricsHeadersStep', () => {
        const step = createParseMetricsHeadersStep()

        it('reads token and size headers, defaulting missing sizes to 0', async () => {
            const message = createTestMessage({
                headers: toHeaders({ token: 'tok', bytes_uncompressed: '120', record_count: '3' }),
            })
            const result = await step({ message })
            expect(isOkResult(result)).toBe(true)
            if (isOkResult(result)) {
                expect(result.value).toMatchObject({
                    kafkaHeaders: { token: 'tok', bytes_uncompressed: '120', record_count: '3' },
                    token: 'tok',
                    bytesUncompressed: 120,
                    bytesUncompressedRecords: 0,
                    bytesCompressed: 0,
                    recordCount: 3,
                })
            }
        })

        it.each([
            ['missing_token', toHeaders({ bytes_uncompressed: '10' })],
            ['parse_error', [{ token: null as unknown as Buffer }]],
        ])('drops with %s and counts it against team "unknown"', async (reason, headers) => {
            const result = await step({ message: createTestMessage({ headers }) })
            expectDrop(result, reason)
            expect(await counterValue(metricMessageDroppedCounter, { reason, team_id: 'unknown' })).toBe(1)
        })

        it.each([['abc'], ['12abc'], ['-5'], ['1.5'], ['']])(
            'drops a message with size header %p instead of poisoning the usage counters',
            async (value) => {
                const result = await step({
                    message: createTestMessage({ headers: toHeaders({ token: 'tok', record_count: value }) }),
                })
                expectDrop(result, 'invalid_size_header')
                expect(
                    await counterValue(metricMessageDroppedCounter, {
                        reason: 'invalid_size_header',
                        team_id: 'unknown',
                    })
                ).toBe(1)
            }
        )
    })

    describe('resolveMetricsTeamStep', () => {
        const teamManager = { getTeam: jest.fn(), getTeamByToken: jest.fn() }
        const step = createResolveMetricsTeamStep(teamManager)

        it('drops an unknown token', async () => {
            teamManager.getTeamByToken.mockResolvedValueOnce(null)
            const result = await step({ token: 'tok' })
            expectDrop(result, 'team_not_found')
            expect(
                await counterValue(metricMessageDroppedCounter, { reason: 'team_not_found', team_id: 'unknown' })
            ).toBe(1)
        })

        it('sends a failed lookup to the DLQ so the message stays replayable', async () => {
            teamManager.getTeamByToken.mockRejectedValueOnce(new Error('pg down'))
            const result = await step({ token: 'tok' })
            expect(isDlqResult(result) && result.reason).toBe('team_lookup_error')
            expect(
                await counterValue(metricMessageDlqCounter, { reason: 'team_lookup_error', team_id: 'unknown' })
            ).toBe(1)
        })

        it('records only a not-found token for capture-logs, never a failed lookup', async () => {
            const unknownTokens = { record: jest.fn() }
            const recordingStep = createResolveMetricsTeamStep(teamManager, unknownTokens)

            teamManager.getTeamByToken.mockResolvedValueOnce(createTestTeam({ id: 7 }))
            await recordingStep({ token: 'known' })
            teamManager.getTeamByToken.mockRejectedValueOnce(new Error('pg down'))
            await recordingStep({ token: 'during_blip' })
            teamManager.getTeamByToken.mockRejectedValueOnce(
                new DependencyUnavailableError('pg down', 'Postgres', new Error('pg down'))
            )
            await expect(recordingStep({ token: 'retriable' })).rejects.toBeDefined()
            expect(unknownTokens.record).not.toHaveBeenCalled()

            teamManager.getTeamByToken.mockResolvedValueOnce(null)
            await recordingStep({ token: 'no_team' })
            expect(unknownTokens.record).toHaveBeenCalledTimes(1)
            expect(unknownTokens.record).toHaveBeenCalledWith('no_team')
        })

        it('rethrows a retriable lookup error so the pipeline retries it and the batch replays', async () => {
            const error = new DependencyUnavailableError('pg down', 'Postgres', new Error('pg down'))
            teamManager.getTeamByToken.mockRejectedValueOnce(error)
            await expect(step({ token: 'tok' })).rejects.toBe(error)
            expect(
                await counterValue(metricMessageDlqCounter, { reason: 'team_lookup_error', team_id: 'unknown' })
            ).toBe(0)
        })

        it('maps phc_local to team 1 only in dev', async () => {
            jest.mocked(isDevEnv).mockReturnValueOnce(true)
            teamManager.getTeam.mockResolvedValueOnce(createTestTeam({ id: 1 }))
            const result = await step({ token: 'phc_local' })
            expect(isOkResult(result) && result.value.teamId).toBe(1)
            expect(teamManager.getTeam).toHaveBeenCalledWith(1)
            expect(teamManager.getTeamByToken).not.toHaveBeenCalled()
        })
    })

    describe('dropQuotaLimitedStep', () => {
        const quotaLimiting = { isTeamTokenQuotaLimited: jest.fn() }
        const step = createDropQuotaLimitedStep(quotaLimiting)
        const input = { token: 'tok', teamId: 7, bytesUncompressed: 500, recordCount: 4 }

        it('drops a quota-limited team and records the drop as usage', async () => {
            quotaLimiting.isTeamTokenQuotaLimited.mockResolvedValueOnce(true)
            const result = await step({ ...input, usage })
            expectDrop(result, 'quota_limited')
            expect(quotaLimiting.isTeamTokenQuotaLimited).toHaveBeenCalledWith('tok', 'metrics_mb_ingested')
            expect([...usage.entries()]).toEqual([
                [7, expect.objectContaining({ bytesDropped: 500, recordsDropped: 4 })],
            ])
            expect(await counterValue(metricMessageDroppedCounter, { reason: 'quota_limited', team_id: '7' })).toBe(1)
        })
    })

    describe('rateLimitMetricsStep', () => {
        const makeValue = (teamId: number, bytesUncompressed: number) => ({
            token: `tok-${teamId}`,
            teamId,
            message: createTestMessage(),
            bytesUncompressed,
            bytesUncompressedRecords: 0,
            bytesCompressed: 0,
            recordCount: 1,
            usage,
        })

        it('returns one result per input in input order, dropping what the limiter dropped', async () => {
            const values = [makeValue(1, 100), makeValue(1, 200), makeValue(2, 300)]
            const rateLimiter = {
                filterMessages: jest.fn().mockResolvedValue({ allowed: [values[0], values[2]], dropped: [values[1]] }),
            }
            const results = await createRateLimitMetricsStep(rateLimiter)(values)

            expect(results).toHaveLength(3)
            expect(isOkResult(results[0]) && results[0].value).toBe(values[0])
            expectDrop(results[1], 'rate_limited')
            expect(isOkResult(results[2]) && results[2].value).toBe(values[2])
            expect(rateLimiter.filterMessages).toHaveBeenCalledTimes(1)
            expect(new Map(usage.entries())).toEqual(
                new Map([
                    [
                        1,
                        expect.objectContaining({
                            bytesAllowed: 100,
                            recordsAllowed: 1,
                            bytesDropped: 200,
                            recordsDropped: 1,
                        }),
                    ],
                    [2, expect.objectContaining({ bytesAllowed: 300, recordsAllowed: 1 })],
                ])
            )
            expect(await counterValue(metricMessageDroppedCounter, { reason: 'rate_limited', team_id: '1' })).toBe(1)
        })
    })

    describe('produceMetricsStep', () => {
        let outputs: jest.Mocked<ReturnType<typeof createMockIngestionOutputs<MetricsOutput | DlqOutput>>>
        const value = Buffer.from('opaque avro packet')
        const kafkaHeaders = { token: 'tok', record_count: '3', 'retention-days': '7', batch_uuid: 'b1' }
        const input = {
            message: createTestMessage({ value, headers: toHeaders(kafkaHeaders) }),
            kafkaHeaders,
            token: 'tok',
            teamId: 7,
            bytesUncompressed: 300,
            recordCount: 3,
        }

        const runStep = async (): Promise<{ result: PipelineResult<void>; sideEffect: Promise<unknown> }> => {
            const result = await createProduceMetricsStep(outputs)(input)
            expect(isOkResult(result)).toBe(true)
            expect(result.sideEffects).toHaveLength(1)
            return { result, sideEffect: result.sideEffects[0] }
        }

        beforeEach(() => {
            outputs = createMockIngestionOutputs<MetricsOutput | DlqOutput>()
        })

        it('produces the packet unchanged with the ClickHouse headers as a side effect', async () => {
            const { sideEffect } = await runStep()
            await sideEffect

            expect(outputs.produce).toHaveBeenCalledWith(METRICS_OUTPUT, {
                value,
                key: null,
                headers: {
                    token: 'tok',
                    team_id: '7',
                    record_count: '3',
                    'retention-days': String(DEFAULT_METRICS_RETENTION_DAYS),
                    batch_uuid: 'b1',
                    source_topic: 'test-topic',
                    source_partition: '5',
                },
            })
            expect(recordMetricsIngested).toHaveBeenCalledWith(7, 300, 3)
        })

        it('returns before the ack and credits the message only after it', async () => {
            let ack: () => void = () => {}
            outputs.produce.mockReturnValueOnce(new Promise<void>((resolve) => (ack = resolve)))

            const { sideEffect } = await runStep()
            expect(recordMetricsIngested).not.toHaveBeenCalled()

            ack()
            await sideEffect
            expect(recordMetricsIngested).toHaveBeenCalledWith(7, 300, 3)
        })

        it('sends a non-retriable failure to the DLQ with the team headers and does not credit it', async () => {
            outputs.produce.mockImplementation((output) =>
                output === METRICS_OUTPUT
                    ? Promise.reject(new MessageSizeTooLarge('too large', new Error('too large')))
                    : Promise.resolve()
            )
            const { sideEffect } = await runStep()
            await sideEffect

            expect(outputs.produce).toHaveBeenCalledTimes(2)
            expect(outputs.produce).toHaveBeenLastCalledWith(
                DLQ_OUTPUT,
                expect.objectContaining({
                    value,
                    headers: expect.objectContaining({
                        token: 'tok',
                        team_id: '7',
                        dlq_reason: 'too large',
                        dlq_step: 'produceMetricsStep',
                    }),
                })
            )
            expect(recordMetricsIngested).not.toHaveBeenCalled()
            expect(await counterValue(metricMessageDlqCounter, { reason: 'MessageSizeTooLarge', team_id: '7' })).toBe(1)
        })

        it('retries a retriable failure and sends the message to the DLQ when the retries run out', async () => {
            jest.useFakeTimers()
            try {
                const error = new DependencyUnavailableError('broker down', 'Kafka', new Error('broker down'))
                outputs.produce.mockImplementation((output) =>
                    output === METRICS_OUTPUT ? Promise.reject(error) : Promise.resolve()
                )

                const { sideEffect } = await runStep()
                await jest.runAllTimersAsync()
                await expect(sideEffect).resolves.toBeUndefined()

                const metricsProduces = outputs.produce.mock.calls.filter(([output]) => output === METRICS_OUTPUT)
                expect(metricsProduces).toHaveLength(5)
                expect(outputs.produce).toHaveBeenLastCalledWith(
                    DLQ_OUTPUT,
                    expect.objectContaining({ headers: expect.objectContaining({ team_id: '7' }) })
                )
                expect(recordMetricsIngested).not.toHaveBeenCalled()
            } finally {
                jest.useRealTimers()
            }
        })

        it('drops a message with no value', async () => {
            const result = await createProduceMetricsStep(outputs)({
                ...input,
                message: createTestMessage({ value: null }),
            })
            expectDrop(result, 'null_value')
            expect(outputs.produce).not.toHaveBeenCalled()
        })
    })

    describe('emitFlaggedLabelsStep', () => {
        let outputs: jest.Mocked<ReturnType<typeof createMockIngestionOutputs<IngestionWarningsOutput>>>

        beforeEach(() => {
            outputs = createMockIngestionOutputs<IngestionWarningsOutput>()
        })

        // The warning limiter is process-wide and keyed by team, so each case uses its own team.
        const runStep = async (teamId: number, header: string | undefined, enabled = true): Promise<unknown[]> => {
            const kafkaHeaders: Record<string, string> = header === undefined ? {} : { [FLAGGED_LABELS_HEADER]: header }
            const input = { teamId, kafkaHeaders }
            const result = await createEmitFlaggedLabelsStep(outputs, () => enabled)(input)
            expect(isOkResult(result)).toBe(true)
            await Promise.all(result.sideEffects)
            return outputs.queueMessages.mock.calls.map(([output, messages]) => {
                expect(output).toBe(INGESTION_WARNINGS_OUTPUT)
                const row = parseJSON(String(messages[0].value))
                return { ...row, details: parseJSON(row.details), timestamp: undefined }
            })
        }

        const flag = { metric: 'jobs', scope: 'attribute', key: 'request_id', distinct_values: 12000 }

        it('warns the team once for each flagged label', async () => {
            const header = JSON.stringify([
                flag,
                flag,
                { ...flag, key: 'trace_id' },
                { ...flag, metric: 'a:attribute:b', key: 'c' },
                { ...flag, metric: 'a', key: 'b:attribute:c' },
            ])

            expect(await runStep(901, header)).toEqual([
                {
                    team_id: 901,
                    type: 'metric_label_high_cardinality',
                    source: 'capture-apm-metrics',
                    timestamp: undefined,
                    details: {
                        metric: 'jobs',
                        scope: 'attribute',
                        key: 'request_id',
                        distinctValues: 12000,
                        category: 'event',
                        severity: 'info',
                        pipelineStep: 'emitFlaggedLabelsStep',
                    },
                },
                expect.objectContaining({ details: expect.objectContaining({ key: 'trace_id' }) }),
                expect.objectContaining({ details: expect.objectContaining({ metric: 'a:attribute:b' }) }),
                expect.objectContaining({ details: expect.objectContaining({ metric: 'a' }) }),
            ])
        })

        it.each([
            ['a team that is not enabled', JSON.stringify([flag]), false],
            ['no header', undefined, true],
            ['a header that is not JSON', '[{', true],
            ['a header that is not a list', JSON.stringify(flag), true],
            ['a flag with an unknown scope', JSON.stringify([{ ...flag, scope: 'other' }]), true],
            ['a flag with no metric', JSON.stringify([{ ...flag, metric: undefined }, null, 7]), true],
        ])('sends nothing for %s', async (_name, header, enabled) => {
            expect(await runStep(902, header, enabled)).toEqual([])
        })
    })

    describe('emitMetricsUsage', () => {
        let outputs: jest.Mocked<ReturnType<typeof createMockIngestionOutputs<AppMetricsOutput>>>

        beforeEach(() => {
            outputs = createMockIngestionOutputs<AppMetricsOutput>()
        })

        it('logs and resolves when the usage produce fails', async () => {
            usage.recordReceived(1, 100, 2)
            outputs.queueMessages.mockRejectedValueOnce(new Error('broker down'))

            await expect(
                emitMetricsUsage(
                    outputs,
                    new UsageRecordBatch(null, { unit: 'bytes', isTeamEnabled: () => false }),
                    usage
                )
            ).resolves.toBeUndefined()
            expect(logger.error).toHaveBeenCalledWith(
                '🔴',
                'Failed to emit usage metrics - billing data may be lost',
                expect.anything()
            )
        })
    })
})
