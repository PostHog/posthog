export interface BatchWritingStoreFlushStats {
    dirtyEntryCount: number
    referencedBatchCount: number
    cacheEntryCount: number
}

export interface BatchWritingStore<TFlushResult> {
    /*
     * Returns a point-in-time summary of entries that would be captured by
     * flush(), plus the batch IDs that currently reference those dirty entries.
     */
    getFlushStats(): BatchWritingStoreFlushStats

    /*
     * Flushes all batch data that needs to be written. A store that leaves
     * its Kafka produces to the caller returns their messages.
     */
    flush(): Promise<TFlushResult>

    /*
     * Releases cache entries associated with the given batch ID.
     * Uses reference counting so entries shared across concurrent batches
     * are only evicted when all referencing batches have completed.
     */
    releaseBatch(batchId: number): void

    /*
     * Stops background work and flushes remaining metrics. Called on graceful shutdown.
     */
    shutdown(): Promise<void>
}
