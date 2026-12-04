import { PersonBatch, PersonSession } from '~/ingestion/common/persons/person-session'
import { BeforeBatchStep } from '~/ingestion/framework/batching-pipeline'
import { ok } from '~/ingestion/framework/results'

export interface PersonsStoreBatchContext {
    personsStoreForBatch: PersonBatch
}

/**
 * BeforeBatch step that opens the batch on the person session and attaches its
 * view to the batch context and each element value.
 *
 * Must run after createEventFiltersBatchAppMetricsBeforeBatchStep so that
 * EventFiltersBatchContext is already present on elements and batchContext.
 */
export function createPersonsStoreBeforeBatchStep<TInput, CInput, CBatch>(
    personSession: PersonSession
): BeforeBatchStep<TInput, CInput, CBatch, CBatch & PersonsStoreBatchContext> {
    return async function personsStoreBeforeBatchStep(input) {
        const personsStoreForBatch = personSession.forBatch(input.batchContext.batchId)
        const batchContext = { ...input.batchContext, personsStoreForBatch }
        return Promise.resolve(ok({ elements: input.elements, batchContext }))
    }
}
