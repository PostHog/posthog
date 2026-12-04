import { FakeUsageIngestion } from '~/common/usage-ingestion/_tests/fake-usage-ingestion'
import { UsageIngestionClient, UsageRecordInput } from '~/common/usage-ingestion/client'

import { CdpUsageReporterService } from './cdp-usage-reporter.service'

describe('CdpUsageReporterService', () => {
    let ingested: UsageRecordInput[][]
    let client: UsageIngestionClient

    beforeEach(() => {
        jest.useFakeTimers()
        ingested = []
        client = {
            ingest: jest.fn((records: UsageRecordInput[]) => {
                ingested.push(records)
                return Promise.resolve()
            }),
        } as unknown as UsageIngestionClient
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    it('bills a retried invocation once', async () => {
        const reporter = new CdpUsageReporterService(client, () => true)
        reporter.reportBillableInvocation({ teamId: 1, usageKey: 'cdp_billable_invocations', recordId: 'event:abc' })
        reporter.reportBillableInvocation({ teamId: 1, usageKey: 'cdp_billable_invocations', recordId: 'event:abc' })
        await reporter.flush()

        expect(ingested[0]).toEqual([
            expect.objectContaining({
                recordId: 'event:abc',
                teamId: 1,
                quantity: 1,
                usageKey: 'cdp_billable_invocations',
            }),
        ])
    })

    it('flushes on its own schedule without a caller flush', async () => {
        const reporter = new CdpUsageReporterService(client, () => true, 1000)
        reporter.reportBillableInvocation({ teamId: 1, usageKey: 'cdp_billable_invocations', recordId: 'event:abc' })

        expect(client.ingest).not.toHaveBeenCalled()

        jest.advanceTimersByTime(1000)
        await Promise.resolve()

        expect(client.ingest).toHaveBeenCalledTimes(1)
    })

    it('records nothing for a team the matcher excludes', async () => {
        const reporter = new CdpUsageReporterService(client, (teamId) => teamId === 2, 1000)
        reporter.reportBillableInvocation({ teamId: 1, usageKey: 'cdp_billable_invocations', recordId: 'event:abc' })
        await reporter.flush()

        expect(client.ingest).not.toHaveBeenCalled()
    })

    it('waits for an in-flight flush and drains records added during it on shutdown', async () => {
        jest.useRealTimers()
        const events: string[] = []
        const firstFlushStarted = Promise.withResolvers<void>()
        const releaseFirstFlush = Promise.withResolvers<void>()
        const usageIngestion = new FakeUsageIngestion({
            beforeRespond: async (recordIds) => {
                if (recordIds.includes('flow:1:1:email')) {
                    firstFlushStarted.resolve()
                    await releaseFirstFlush.promise
                    events.push('first_flush_resolved')
                }
            },
        })
        const realClient = await usageIngestion.start()

        try {
            const reporter = new CdpUsageReporterService(realClient, () => true, 60_000)
            reporter.reportBillableInvocation({
                teamId: 1,
                usageKey: 'workflow_emails_sent',
                recordId: 'flow:1:1:email',
            })

            const inFlightFlush = reporter.flush()
            const first = await Promise.race([
                firstFlushStarted.promise.then(() => 'flush_started' as const),
                inFlightFlush.then(() => 'flush_exited_early' as const),
            ])
            expect(first).toBe('flush_started')

            const shutdownPromise = reporter.shutdown().then(() => {
                events.push('shutdown_resolved')
            })
            await new Promise((resolve) => setImmediate(resolve))

            reporter.reportBillableInvocation({
                teamId: 1,
                usageKey: 'workflow_emails_sent',
                recordId: 'flow:2:1:email',
            })
            releaseFirstFlush.resolve()
            await Promise.all([inFlightFlush, shutdownPromise])

            expect(events).toEqual(['first_flush_resolved', 'shutdown_resolved'])
            expect(usageIngestion.accepted.map((record) => record.recordId)).toEqual([
                'flow:1:1:email',
                'flow:2:1:email',
            ])
        } finally {
            releaseFirstFlush.resolve()
            await usageIngestion.stop()
        }
    })
})
