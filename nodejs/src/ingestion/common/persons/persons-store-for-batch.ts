import { DateTime } from 'luxon'

import { PersonMessage } from '~/common/persons/person-message'
import { CreatePersonResult } from '~/common/utils/db/db'
import { Properties } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

import { EventOps } from './person-update'
import { FlushResult, MergePersonsRequest, MergePersonsResult, PersonsStore } from './persons-store'

/**
 * A view of PersonsStore with batchId bound at construction time.
 * Created once per batch in the BeforeBatch hook and flows into element values
 * via batchContext, eliminating batchId? from individual step method signatures.
 *
 * Excludes root lifecycle helpers that need the underlying singleton store directly,
 * but retains flush/shutdown so callers can flush buffered writes after processing.
 */
export type PersonsStoreForBatch = Omit<
    PersonsStore,
    | 'fetchForChecking'
    | 'fetchForUpdate'
    | 'applyEventOps'
    | 'createPerson'
    | 'updatePersonWithPropertiesDiffForUpdate'
    | 'mergePersons'
    | 'prefetchPersons'
    | 'releaseBatch'
    | 'getFlushStats'
> & {
    fetchForChecking(teamId: number, distinctId: string): Promise<InternalPerson | null>
    fetchForUpdate(teamId: number, distinctId: string): Promise<InternalPerson | null>
    applyEventOps(person: InternalPerson, ops: EventOps, distinctId: string): Promise<[InternalPerson, PersonMessage[]]>
    createPerson(
        createdAt: DateTime,
        properties: Properties,
        teamId: number,
        isUserId: number | null,
        isIdentified: boolean,
        uuid: string,
        primaryDistinctId: { distinctId: string; version?: number },
        extraDistinctIds?: { distinctId: string; version?: number }[]
    ): Promise<CreatePersonResult>
    updatePersonWithPropertiesDiffForUpdate(
        person: InternalPerson,
        propertiesToSet: Properties,
        propertiesToUnset: string[],
        otherUpdates: Partial<InternalPerson>,
        distinctId: string,
        forceUpdate?: boolean
    ): Promise<[InternalPerson, PersonMessage[], boolean]>
    mergePersons(request: MergePersonsRequest): Promise<MergePersonsResult>
    prefetchPersons(teamDistinctIds: { teamId: number; distinctId: string; batchId: number }[]): Promise<void>
    readonly batchId: number
}

export class BatchBoundPersonsStore implements PersonsStoreForBatch {
    constructor(
        private readonly store: PersonsStore,
        public readonly batchId: number
    ) {}

    fetchForChecking(teamId: number, distinctId: string): Promise<InternalPerson | null> {
        return this.store.fetchForChecking(teamId, distinctId, this.batchId)
    }

    applyEventOps(
        person: InternalPerson,
        ops: EventOps,
        distinctId: string
    ): Promise<[InternalPerson, PersonMessage[]]> {
        return this.store.applyEventOps(person, ops, distinctId, this.batchId)
    }

    fetchForUpdate(teamId: number, distinctId: string): Promise<InternalPerson | null> {
        return this.store.fetchForUpdate(teamId, distinctId, this.batchId)
    }

    createPerson(
        createdAt: DateTime,
        properties: Properties,
        teamId: number,
        isUserId: number | null,
        isIdentified: boolean,
        uuid: string,
        primaryDistinctId: { distinctId: string; version?: number },
        extraDistinctIds?: { distinctId: string; version?: number }[]
    ): Promise<CreatePersonResult> {
        return this.store.createPerson(
            createdAt,
            properties,
            teamId,
            isUserId,
            isIdentified,
            uuid,
            primaryDistinctId,
            extraDistinctIds,
            this.batchId
        )
    }

    mergePersons(request: MergePersonsRequest): Promise<MergePersonsResult> {
        return this.store.mergePersons(request, this.batchId)
    }

    prefetchPersons(teamDistinctIds: { teamId: number; distinctId: string; batchId: number }[]): Promise<void> {
        return this.store.prefetchPersons(teamDistinctIds)
    }

    updatePersonWithPropertiesDiffForUpdate(
        person: InternalPerson,
        propertiesToSet: Properties,
        propertiesToUnset: string[],
        otherUpdates: Partial<InternalPerson>,
        distinctId: string,
        forceUpdate?: boolean
    ): Promise<[InternalPerson, PersonMessage[], boolean]> {
        return this.store.updatePersonWithPropertiesDiffForUpdate(
            person,
            propertiesToSet,
            propertiesToUnset,
            otherUpdates,
            distinctId,
            this.batchId,
            forceUpdate
        )
    }

    personPropertiesSize(personId: string, teamId: number): Promise<number> {
        return this.store.personPropertiesSize(personId, teamId)
    }

    flush(): Promise<FlushResult[]> {
        return this.store.flush()
    }

    shutdown(): Promise<void> {
        return this.store.shutdown()
    }
}
