import { UsageIngestionClient } from '~/common/usage-ingestion/client'
import { UsageRecordBatch } from '~/common/usage-ingestion/usage-record-batch'
import { logger } from '~/common/utils/logger'
import { ValueMatcher } from '~/types'

const DEFAULT_FLUSH_INTERVAL_MS = 10_000
const MAX_PENDING_RECORDS = 2_000

export interface CdpBillableInvocation {
    teamId: number
    usageKey:
        | 'cdp_billable_invocations'
        | 'workflow_billable_invocations'
        | 'workflow_emails_sent'
        | 'workflow_push_sent'
        | 'workflow_sms_sent'
    recordId: string
}

export class CdpUsageReporterService {
    private batch: UsageRecordBatch
    private timer: NodeJS.Timeout | null = null

    constructor(
        client: UsageIngestionClient | null,
        isTeamEnabled: ValueMatcher<number>,
        private readonly flushIntervalMs: number = DEFAULT_FLUSH_INTERVAL_MS
    ) {
        this.batch = new UsageRecordBatch(client, { unit: 'invocations', isTeamEnabled })
    }

    reportBillableInvocation(invocation: CdpBillableInvocation): void {
        this.batch.add(invocation.teamId, invocation.usageKey, invocation.recordId)
        if (this.batch.size >= MAX_PENDING_RECORDS) {
            void this.flush()
            return
        }
        this.scheduleFlush()
    }

    async flush(): Promise<void> {
        await this.send(() => this.batch.flush())
    }

    async shutdown(): Promise<void> {
        await this.send(() => this.batch.drain())
    }

    private async send(sendBatch: () => Promise<unknown>): Promise<void> {
        if (this.timer) {
            clearTimeout(this.timer)
            this.timer = null
        }
        try {
            await sendBatch()
        } catch (error) {
            logger.warn('\u26a0\ufe0f', 'failed to flush cdp usage records', { error: String(error) })
        }
    }

    private scheduleFlush(): void {
        if (this.timer || this.batch.size === 0) {
            return
        }
        this.timer = setTimeout(() => void this.flush(), this.flushIntervalMs)
        this.timer.unref()
    }
}
