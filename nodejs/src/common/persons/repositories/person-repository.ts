import { InternalPerson, Team, TeamId } from '~/types'

export type InternalPersonWithDistinctId = InternalPerson & {
    distinct_id: string
}

export class PersonPropertiesSizeViolationError extends Error {
    constructor(
        message: string,
        public teamId: number,
        public personId?: string,
        public distinctId?: string
    ) {
        super(message)
        this.name = 'PersonPropertiesSizeViolationError'
    }
    readonly isRetriable = false
}

/**
 * A lifecycle-mark claim lost to a live claim by another operation (a delete
 * saga mid-flight, or a concurrent merge on the same event). At most one live
 * operation may hold a person; callers back off and retry, by which time the
 * winner has usually finished.
 */
export class PersonClaimedByLifecycleOpError extends Error {
    constructor(
        message: string,
        public teamId: number
    ) {
        super(message)
        this.name = 'PersonClaimedByLifecycleOpError'
    }
}

/**
 * Read-only person lookups backed by personhog gRPC. Used by services that
 * only need to fetch person data (CDP, error tracking, future pipelines).
 * Always uses eventual consistency.
 */
export interface PersonReadRepository {
    fetchPerson(teamId: Team['id'], distinctId: string, callerTag?: string): Promise<InternalPerson | undefined>

    fetchPersonsByDistinctIds(
        teamPersons: { teamId: TeamId; distinctId: string }[],
        callerTag?: string
    ): Promise<InternalPersonWithDistinctId[]>

    fetchPersonsByPersonIds(
        teamPersons: { teamId: TeamId; personId: string }[],
        callerTag?: string
    ): Promise<InternalPerson[]>

    fetchDistinctIdsForPersons(
        teamId: TeamId,
        personIntIds: string[],
        options?: { limitPerPerson?: number },
        callerTag?: string
    ): Promise<Record<string, string[]>>
}

export interface ConsistentPersonReader {
    /** Whether an answer shows every write the leader has applied, so a property it lacks is absent. */
    readonly readsLeader: boolean
    /** `personId` is the bigint row id, not the uuid. */
    fetchPersonById(teamId: TeamId, personId: string, callerTag?: string): Promise<InternalPerson | null>
}
