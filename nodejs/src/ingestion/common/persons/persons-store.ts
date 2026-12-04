import { DateTime } from 'luxon'

import { PersonMessage } from '~/common/persons/person-message'
import { CreatePersonResult } from '~/common/utils/db/db'
import { BatchWritingStore } from '~/ingestion/common/stores/batch-writing-store'
import { Properties } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

import { MergeMode } from './person-merge-types'
import { EventOps } from './person-update'

export type FlushResult = {
    messages: PersonMessage[]
    teamId: number
    distinctId?: string
    uuid?: string
}

/** One source distinct id to merge into the target, with the event that asked for it. */
export interface MergePersonsSource {
    distinctId: string
    eventUuid: string
}

/** Per-source merge verdicts. The PersonHog store never returns 'skipped_race' or 'failed_*'. */
export type MergePersonsOutcome =
    | 'merged'
    | 'noop_same_person'
    | 'attached'
    | 'skipped_illegal'
    | 'skipped_already_identified'
    | 'skipped_conflict'
    | 'skipped_move_limit'
    /**
     * Definitively refused before destroying anything; the recorded
     * verdict replays on every retry, so the pair settles as a lost merge.
     */
    | 'skipped_refused'
    | 'skipped_race'
    | 'failed_source_not_found'
    | 'failed_target_not_found'
    | 'failed_source_has_distinct_ids'
    | 'error'
    /**
     * A verdict this build cannot name, from a backend running ahead;
     * distinct from 'error' because the merge may well have happened.
     */
    | 'unknown'

export interface MergePersonsSourceResult {
    sourceDistinctId: string
    outcome: MergePersonsOutcome
    /**
     * The backend's durability statement: false means a retry under the
     * same op id may change the answer. Absent is settled.
     */
    settled?: boolean
    /** The source person the verdict speaks about. The PersonHog store never sets it. */
    sourcePersonUuid?: string
    /**
     * The source person this verdict destroyed, present only on a merged
     * source. Merging away is permanent, so a caller may reconcile cached
     * state against it without re-reading, including entries cached under
     * distinct ids the request never named. Absent or null on every other
     * verdict.
     */
    sourcePersonId?: string | null
}

export interface MergePersonsRequest {
    teamId: number
    targetDistinctId: string
    /**
     * Ordered; earlier sources beat later ones on property precedence,
     * the target beats all. More than one source only from a fold plan.
     */
    sources: MergePersonsSource[]
    /**
     * The source belonging to the event that initiated this request; not
     * always the first source, because a fold plan's first event can be
     * dropped before the person step.
     */
    triggerSourceDistinctId?: string
    /** The merge event's property ops, applied to the survivor. */
    eventOps: EventOps
    /**
     * The merge-triggering event's uuid, the idempotency root: the store
     * derives its durable op ids from it, so a repeated delivery of the
     * same event must present the same value and cannot merge twice.
     */
    eventUuid: string
    /** $merge_dangerously legally merges already-identified sources; $identify does not. */
    allowIdentifiedSources: boolean
    /**
     * The caller's move policy, from the same config the processor's
     * over-limit handling reads; the store bounds its moves by it.
     */
    mergeMode: MergeMode
    /**
     * Merge event created_at, epoch millis; consulted only where a person
     * is born from the request. Otherwise the survivor keeps the earliest
     * created_at among the merged persons.
     */
    createdAtMs: number
}

/** The trigger id marks a fold request, so a single-pair fold counts as one too. */
export function isFoldRequest(request: MergePersonsRequest): boolean {
    return request.sources.length > 1 || request.triggerSourceDistinctId !== undefined
}

export type MergeFoldAbortReason = 'limit' | 'conflict' | 'refused' | 'deadlock' | 'error'

export interface MergePersonsResult {
    /** The surviving person; null when the merge settled without one. */
    survivor: InternalPerson | null
    results: MergePersonsSourceResult[]
    /** Post-commit ClickHouse production the caller may chain on. The PersonHog store never sets it. */
    kafkaAck?: Promise<void>
    /** Whether the caller still needs its follow-up property update; absent means true. The PersonHog store never sets it. */
    survivorNeedsUpdate?: boolean
    /** Multi-source only: the fold did not apply and the caller falls back to per-event merges. */
    foldAborted?: MergeFoldAbortReason
}

export interface PersonsStore extends BatchWritingStore<FlushResult> {
    /** Existence-class read; replica-backed. */
    fetchForChecking(teamId: number, distinctId: string, batchId: number): Promise<InternalPerson | null>

    /** Update-class read from the authoritative side; its answer feeds writes. */
    fetchForUpdate(teamId: number, distinctId: string, batchId: number): Promise<InternalPerson | null>

    createPerson(
        createdAt: DateTime,
        properties: Properties,
        teamId: number,
        isUserId: number | null,
        isIdentified: boolean,
        uuid: string,
        primaryDistinctId: { distinctId: string; version?: number },
        extraDistinctIds: { distinctId: string; version?: number }[] | undefined,
        batchId: number
    ): Promise<CreatePersonResult>

    /**
     * Applies one event's extracted ops to a person, resolving what they
     * mean against this store's own state.
     */
    applyEventOps(
        person: InternalPerson,
        ops: EventOps,
        distinctId: string,
        batchId: number
    ): Promise<[InternalPerson, PersonMessage[]]>

    /**
     * Updates person for regular updates with specific properties to set and unset
     */
    updatePersonWithPropertiesDiffForUpdate(
        person: InternalPerson,
        propertiesToSet: Properties,
        propertiesToUnset: string[],
        otherUpdates: Partial<InternalPerson>,
        distinctId: string,
        batchId: number,
        forceUpdate?: boolean
    ): Promise<[InternalPerson, PersonMessage[], boolean]>

    /**
     * Merge the sources into the target through the identity service's
     * saga. Settled verdicts come back as per-source outcomes; retryable
     * conflicts throw for the caller's retry loop.
     */
    mergePersons(request: MergePersonsRequest, batchId: number): Promise<MergePersonsResult>

    personPropertiesSize(personId: string, teamId: number): Promise<number>

    /**
     * Stop any background work (e.g., periodic metric emission) and flush
     * remaining accumulated metrics. Called on graceful shutdown. Does NOT
     * clear data caches.
     */
    shutdown(): Promise<void>

    /**
     * Best-effort cache warmer. Entries carry their own batchIds so one
     * fetch can serve concurrent batches' eviction tracking.
     */
    prefetchPersons(teamDistinctIds: { teamId: number; distinctId: string; batchId: number }[]): Promise<void>

    /**
     * Flushes the batch
     */
    flush(): Promise<FlushResult[]>

    /**
     * Releases cache entries associated with the given batch ID, using reference
     * counting so entries shared across concurrent batches are only evicted when
     * all referencing batches have completed.
     */
    releaseBatch(batchId: number): void
}
