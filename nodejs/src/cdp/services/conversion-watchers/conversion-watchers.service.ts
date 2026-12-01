import { Pool } from 'pg'
import { Counter, Gauge } from 'prom-client'

import { LazyPool } from '~/cdp/utils/lazy-pool'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { ConversionWatcherRow, CyclotronJobInvocationResult } from '../../types'

const counterConversionWatchersInserted = new Counter({
    name: 'cdp_conversion_watchers_inserted',
    help: 'Conversion watcher rows written at run start, one per enrolled run on a goal workflow.',
})

const counterConversionWatchersFailed = new Counter({
    name: 'cdp_conversion_watchers_failed',
    help: 'Watcher rows dropped because the insert failed. Each one is a run whose conversion can never be counted, so the conversion rate under-reports by exactly this much.',
})

const gaugeConversionWatchersPending = new Gauge({
    name: 'cdp_conversion_watchers_pending_rows',
    help: 'Watcher rows queued in memory waiting for the next flush. Resets to 0 after each flush.',
})

const INSERT_CHUNK_SIZE = 1000

export class ConversionWatchersService {
    private queuedRows: ConversionWatcherRow[] = []
    private readonly pool: LazyPool
    private inFlight = new Set<Promise<unknown>>()

    constructor(databaseUrl: string | undefined, maxConnections?: number) {
        this.pool = new LazyPool(databaseUrl, maxConnections, (err) => {
            logger.error('⚠️', 'Conversion watcher pool error', { err })
        })
    }

    public async stop(): Promise<void> {
        await this.pool.end(() => Promise.all([...this.inFlight].map((operation) => operation.catch(() => {}))))
    }

    public queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            if (result.conversionWatchers.length) {
                this.queuedRows.push(...result.conversionWatchers)
            }
        }
        gaugeConversionWatchersPending.set(this.queuedRows.length)
    }

    private track<T>(operation: Promise<T>): Promise<T> {
        this.inFlight.add(operation)
        void operation.catch(() => {}).finally(() => this.inFlight.delete(operation))
        return operation
    }

    public async flush(): Promise<void> {
        await this.track(this.writeQueuedRows())
    }

    private async writeQueuedRows(): Promise<void> {
        if (!this.queuedRows.length) {
            return
        }
        const rows = this.queuedRows
        this.queuedRows = []
        gaugeConversionWatchersPending.set(0)

        const pool = this.pool.get()
        if (!pool) {
            counterConversionWatchersFailed.inc(rows.length)
            logger.error('⚠️', 'Dropping conversion watchers: no cyclotron database configured', {
                count: rows.length,
            })
            return
        }

        for (let offset = 0; offset < rows.length; offset += INSERT_CHUNK_SIZE) {
            const chunk = rows.slice(offset, offset + INSERT_CHUNK_SIZE)
            try {
                await this.insertChunk(pool, chunk)
                counterConversionWatchersInserted.inc(chunk.length)
            } catch (err) {
                counterConversionWatchersFailed.inc(chunk.length)
                logger.error('⚠️', 'Failed to insert conversion watchers', { err, count: chunk.length })
                captureException(err)
            }
        }
    }

    private async insertChunk(pool: Pool, rows: ConversionWatcherRow[]): Promise<void> {
        const values: any[] = []
        const placeholders = rows.map((row, index) => {
            const base = index * 11
            values.push(
                row.id,
                row.team_id,
                row.function_id,
                row.run_id,
                row.parent_run_id,
                row.distinct_id,
                row.person_id,
                row.flow_version,
                JSON.stringify(row.goal),
                row.created_at,
                row.expires_at
            )
            return `($${base + 1}, $${base + 2}, $${base + 3}, $${base + 4}, $${base + 5}, $${base + 6}, $${base + 7}, $${base + 8}, $${base + 9}, $${base + 10}, $${base + 11})`
        })

        await pool.query(
            `INSERT INTO conversion_watchers
                (id, team_id, function_id, run_id, parent_run_id, distinct_id, person_id, flow_version, goal, created_at, expires_at)
             VALUES ${placeholders.join(', ')}
             ON CONFLICT (id) DO NOTHING`,
            values
        )
    }
}
