import { Histogram } from 'prom-client'

import { RustExecResult, programKey } from './rust-vm'

export const hogvmRustBatchFlushSize = new Histogram({
    name: 'hogvm_rust_batch_flush_size',
    help: 'Number of invocations of one hog program executed in a single executeBatch call',
    buckets: [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000],
})

export type RunBatchFn = (program: unknown[], events: unknown[]) => Promise<RustExecResult[]>

interface QueueEntry {
    globals: unknown
    resolve: (result: RustExecResult) => void
    reject: (error: unknown) => void
}

interface ProgramQueue {
    bytecode: unknown[]
    entries: QueueEntry[]
}

export const DEFAULT_MAX_BATCH_SIZE = 500

export class RustVmBatchScheduler {
    private queues = new Map<string, ProgramQueue>()
    private flushScheduled = false

    constructor(
        private runBatch: RunBatchFn,
        private maxBatchSize: number = DEFAULT_MAX_BATCH_SIZE
    ) {}

    public execute(bytecode: unknown[], globals: unknown): Promise<RustExecResult> {
        return new Promise((resolve, reject) => {
            const key = programKey(bytecode)
            let queue = this.queues.get(key)
            if (!queue) {
                queue = { bytecode, entries: [] }
                this.queues.set(key, queue)
            }
            queue.entries.push({ globals, resolve, reject })

            if (queue.entries.length >= this.maxBatchSize) {
                this.queues.delete(key)
                this.dispatch(queue)
                return
            }

            if (!this.flushScheduled) {
                this.flushScheduled = true
                setImmediate(() => this.flush())
            }
        })
    }

    private flush(): void {
        this.flushScheduled = false
        const queues = this.queues
        this.queues = new Map()
        for (const queue of queues.values()) {
            this.dispatch(queue)
        }
    }

    private dispatch({ bytecode, entries }: ProgramQueue): void {
        hogvmRustBatchFlushSize.observe(entries.length)
        this.runBatch(
            bytecode,
            entries.map((entry) => entry.globals)
        )
            .then((results) => {
                if (results.length !== entries.length) {
                    throw new Error(`executeBatch returned ${results.length} results for ${entries.length} events`)
                }
                entries.forEach((entry, index) => entry.resolve(results[index]))
            })
            .catch((error) => {
                entries.forEach((entry) => entry.reject(error))
            })
    }
}
