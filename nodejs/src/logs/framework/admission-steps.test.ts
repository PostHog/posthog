import { Message } from 'node-rdkafka'

import { logsRecordsDroppedByReasonCounter, logsRecordsDroppedCounter } from '../logs-ingestion-consumer'
import type { LogsIngestionMessage } from '../types'
import { LogsAdmissionInput, LogsBatchUsage, reportDroppedUsage } from './admission-steps'
import { LogsPipelineContext } from './logs-pipeline-context'
import { createLogsAdmissionPipeline, runChunkPipeline } from './logs-pipelines'

const message = (overrides: Partial<LogsIngestionMessage>): LogsIngestionMessage => ({
    token: 'phc_allowed',
    teamId: 1,
    message: {} as Message,
    bytesUncompressed: 100,
    bytesUncompressedRecords: 100,
    bytesCompressed: 50,
    recordCount: 1,
    sentAsInternalLogs: false,
    ...overrides,
})

type LabelledCounter = {
    get(): Promise<{ values: { labels: Partial<Record<string, string | number>>; value: number }[] }>
}

const counterValues = async (counter: LabelledCounter, label: string): Promise<Record<string, number>> =>
    Object.fromEntries((await counter.get()).values.map(({ labels, value }) => [String(labels[label]), value]))

describe('logs admission steps', () => {
    beforeEach(() => {
        logsRecordsDroppedByReasonCounter.reset()
        logsRecordsDroppedCounter.reset()
    })

    it('counts dropped records by the reason each admission step dropped them for', async () => {
        const backfill = message({ teamId: 3, token: 'phc_backfill', recordCount: 7, backfillRequested: true })
        const unbilledBackfill = message({
            teamId: 3,
            token: 'phc_backfill',
            recordCount: 100,
            backfillRequested: true,
            verifiedAsInternalLogs: { source: 'hog_function', billed: false, teamRules: false, serviceName: 'x' },
        })
        const quotaLimited = message({ teamId: 1, token: 'phc_quota', recordCount: 10 })
        const rateLimited = message({ teamId: 2, token: 'phc_rate', recordCount: 5 })
        const allowed = message({ teamId: 2, token: 'phc_allowed', recordCount: 1000 })

        const context = {
            identity: { quotaResource: 'logs_mb_ingested' },
            gates: { backfillEnabledTeams: '' },
            deps: {
                quotaLimiting: {
                    isTeamTokenQuotaLimited: (token: string) => Promise.resolve(token === 'phc_quota'),
                },
            },
            usageMetrics: { queueUsageMetric: jest.fn() },
            rateLimiter: {
                filterMessages: (messages: LogsIngestionMessage[]) =>
                    Promise.resolve({
                        allowed: messages.filter((m) => m.token !== 'phc_rate'),
                        dropped: messages.filter((m) => m.token === 'phc_rate'),
                    }),
            },
        } as unknown as LogsPipelineContext

        const usage = new LogsBatchUsage()
        await runChunkPipeline<LogsAdmissionInput, LogsAdmissionInput, Record<string, never>>(
            createLogsAdmissionPipeline(context),
            [backfill, unbilledBackfill, quotaLimited, rateLimited, allowed].map((m) => ({ ...m, usage }))
        )
        reportDroppedUsage(usage)

        expect(await counterValues(logsRecordsDroppedByReasonCounter, 'reason')).toEqual({
            backfill_not_enabled: 7,
            quota_limited: 10,
            rate_limited: 5,
        })
        expect(await counterValues(logsRecordsDroppedCounter, 'team_id')).toEqual({ '1': 10, '2': 5, '3': 7 })
    })
})
