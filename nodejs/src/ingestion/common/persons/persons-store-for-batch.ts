import { InternalPerson } from '~/types'

import { EventOps } from './person-update'
import {
    CreatePersonRequest,
    CreatePersonResult,
    MergePersonsRequest,
    MergePersonsResult,
    PersonsStore,
} from './persons-store'

/**
 * A view of PersonsStore with batchId bound at construction time.
 * Created once per batch in the BeforeBatch hook and flows into element values
 * via batchContext, eliminating batchId from individual step method signatures.
 */
export class BatchBoundPersonsStore {
    constructor(
        private readonly store: PersonsStore,
        public readonly batchId: number
    ) {}

    fetchForChecking(teamId: number, distinctId: string): Promise<InternalPerson | null> {
        return this.store.fetchForChecking(teamId, distinctId, this.batchId)
    }

    fetchForUpdate(teamId: number, distinctId: string): Promise<InternalPerson | null> {
        return this.store.fetchForUpdate(teamId, distinctId, this.batchId)
    }

    createPerson(request: CreatePersonRequest): Promise<CreatePersonResult> {
        return this.store.createPerson(request, this.batchId)
    }

    applyEventOps(person: InternalPerson, ops: EventOps, distinctId: string): Promise<InternalPerson> {
        return this.store.applyEventOps(person, ops, distinctId, this.batchId)
    }

    mergePersons(request: MergePersonsRequest): Promise<MergePersonsResult> {
        return this.store.mergePersons(request)
    }

    prefetchPersons(teamDistinctIds: { teamId: number; distinctId: string; batchId: number }[]): Promise<void> {
        return this.store.prefetchPersons(teamDistinctIds)
    }
}

/** The view's public surface, without the private members that would keep a test double from satisfying it. */
export type PersonsStoreForBatch = Pick<BatchBoundPersonsStore, keyof BatchBoundPersonsStore>
