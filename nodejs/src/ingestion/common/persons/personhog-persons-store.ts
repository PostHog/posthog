import { Code, ConnectError } from '@connectrpc/connect'
import { DateTime } from 'luxon'
import pLimit from 'p-limit'
import { Counter } from 'prom-client'

import { buildIntegerMatcher } from '~/common/config/matchers'
import { TRANSPORT_MAX_BACKOFF_MS, TRANSPORT_MAX_RETRIES } from '~/common/personhog/grpc-retry'
import {
    DistinctIdKey,
    MergeSagaResult,
    NOT_APPLIED_METADATA_KEY,
    SEMANTIC_REFUSAL_METADATA_KEY,
    SEMANTIC_REFUSAL_OP_ID_REUSED,
} from '~/common/personhog/identity'
import { errorClassLabel } from '~/common/personhog/metrics'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import {
    PersonIdentity,
    PersonhogFencedError,
    PersonhogPropertiesDepthError,
    PersonhogPropertiesSizeError,
} from '~/common/personhog/persons'
import { personResolveKeysPerCallHistogram } from '~/common/persons/metrics'
import { PersonMessage } from '~/common/persons/person-message'
import { PersonClaimedByLifecycleOpError } from '~/common/persons/repositories/person-repository'
import { PersonRepositoryTransaction } from '~/common/persons/repositories/person-repository-transaction'
import { CreatePersonResult } from '~/common/utils/db/db'
import { logger } from '~/common/utils/logger'
import { NoRowsUpdatedError } from '~/common/utils/utils'
import { BatchWritingStoreFlushStats } from '~/ingestion/common/stores/batch-writing-store'
import { Properties } from '~/plugin-scaffold'
import { InternalPerson, ValueMatcher } from '~/types'

import { MergeMode, PersonMergeCallFailedError, PersonMergeNotAppliedError } from './person-merge-types'
import { EventOps, applyEventPropertyUpdates, computeOpsScalarUpdates, foldOps, refineEventOps } from './person-update'
import { mergeOpIdFromRequest } from './person-uuid'
import { FlushResult, MergePersonsRequest, MergePersonsResult, PersonsStore, isFoldRequest } from './persons-store'
import { BatchBoundPersonsStore, PersonsStoreForBatch } from './persons-store-for-batch'

export const personhogStoreFlushCounter = new Counter({
    name: 'personhog_store_flush_ops_total',
    help: 'Lane write outcomes across the flush and merge-side paths, by outcome',
    labelNames: ['outcome'],
})

export const personhogStoreCachePurgeCounter = new Counter({
    name: 'personhog_store_cache_purge_total',
    help: 'Cache entries (resolution edges and person documents) discarded by a purge, by reason',
    labelNames: ['reason'],
})

export const personhogStoreMergeDrainCounter = new Counter({
    name: 'personhog_store_merge_drain_total',
    help: 'What the pre-merge drain did with each affected lane, by action',
    labelNames: ['action'],
})

export const personhogStoreShadowShedCounter = new Counter({
    name: 'personhog_store_shadow_shed_segments_total',
    help: 'Unwritten segments discarded at batch release in shadow mode, where a failed flush cannot fail the batch',
})

export const personhogStoreFlushErrorCounter = new Counter({
    name: 'personhog_store_flush_errors_total',
    help: 'Lane writes that failed without a classified outcome, by error class; the breakdown of flush_ops error',
    labelNames: ['error'],
})

export const personhogStorePrefetchFailedCounter = new Counter({
    name: 'personhog_store_prefetch_failed_total',
    help: 'Batch prefetches that failed, degrading the batch to resolving each distinct id on first touch',
})

export const personhogStorePrefetchAnswerCounter = new Counter({
    name: 'personhog_store_prefetch_answers_total',
    help: 'What became of each distinct id a prefetch resolved, by outcome',
    labelNames: ['outcome'],
})

export const personhogStorePrefetchOverlappingKeysCounter = new Counter({
    name: 'personhog_store_prefetch_overlapping_keys_total',
    help: 'Distinct ids a prefetch sent while an earlier prefetch covering them had not settled',
})

export const personhogStoreUnsupportedFieldCounter = new Counter({
    name: 'personhog_store_unsupported_field_total',
    help: 'Direct updates refused because they carried a field this backend cannot write, by field',
    labelNames: ['field'],
})

export const personhogStoreMergeCallFailedCounter = new Counter({
    name: 'personhog_store_merge_call_failed_total',
    help: 'Merge calls that failed with no verdict, retried and then given up, by error class',
    labelNames: ['error'],
})

export const personhogStoreMergeOutcomeCounter = new Counter({
    name: 'personhog_store_merge_outcomes_total',
    help: 'Merge saga per-source outcomes observed by the ingestion client, by outcome',
    labelNames: ['outcome'],
})

export const personhogStoreSamePersonMergeCounter = new Counter({
    name: 'personhog_store_same_person_merge_total',
    help: 'Merges whose target and sources already shared one person, by action: settled without the identity call, or sent to identity and why',
    labelNames: ['action'],
})

export const personhogStoreMergeSurvivorReadCounter = new Counter({
    name: 'personhog_store_merge_survivor_read_total',
    help: 'Merges that folded no source and answered a survivor without properties, so the store read the leader document',
})

export interface PersonhogPersonsStoreOptions {
    /** Bounds concurrent RPC fan-out; separate from the Postgres store's same-named pool option. */
    maxConcurrentUpdates: number
    /** Mirrors the Postgres store's option; both stores must be given the same value. */
    updateAllProperties: boolean
    /** The saga's per-source move guard for SYNC mode, which carries no limit of its own. */
    syncMergeMoveLimit: number
    /** The injected repository's per-request timeout; the flush's lane wait derives from it. */
    requestTimeoutMs: number
    mergeTimeoutMs: number
    /**
     * How long a flush writes a lane again after a retriable transport error, counted from the start
     * of the first lane write that fails this way. Zero turns the retry off, and the first such error
     * fails the flush. A flush that retries holds the consumer's request open, so this budget plus one
     * call in progress must end before the consumer's revoke drain timeout. The budget bounds only the
     * transport retries. After the transport recovers, a lane that a lifecycle op still fences waits
     * for the fence wait budget instead, and that wait can end after the revoke drain timeout.
     */
    flushTransientRetryBudgetMs: number
    settleSamePersonMergesTeamAllowlist: string
}

const DEFAULT_OPTIONS: PersonhogPersonsStoreOptions = {
    maxConcurrentUpdates: 10,
    updateAllProperties: false,
    syncMergeMoveLimit: 10_000,
    requestTimeoutMs: 3_000,
    mergeTimeoutMs: 35_000,
    flushTransientRetryBudgetMs: 10_000,
    settleSamePersonMergesTeamAllowlist: '',
}

const CALLER_TAG = 'ingestion/personhog-store'

type ResolveSite =
    | 'prefetch'
    | 'fetch_for_checking'
    | 'fetch_for_update'
    | 'merge_participants'
    | 'redirect_survivor'
    | 'held_lanes'

type CacheFillOutcome = 'cached_found' | 'cached_absent' | 'filled' | 'already_resolved' | 'stale_generation'

/** SYNC uses the store's limit; other modes carry their own, validated at startup. */
function moveLimitFor(mergeMode: MergeMode, syncMergeMoveLimit: number): number {
    return mergeMode.type === 'SYNC' ? syncMergeMoveLimit : mergeMode.limit
}

/** The event name stamped on creation calls; per-event names are consumed at fold time. */
export const CREATE_EVENT_NAME = '$create_person'

/** The event name stamped on direct diff updates, which carry no originating event. */
const DIRECT_UPDATE_EVENT_NAME = '$direct_update'

/** A person field the leader's update RPC cannot express; failing loudly beats silent divergence. */
export class PersonhogUnsupportedFieldError extends Error {
    constructor(fields: string[]) {
        super(`PersonhogPersonsStore cannot write person field(s): ${fields.join(', ')}`)
        this.name = 'PersonhogUnsupportedFieldError'
    }
}

/** Redirect re-entries one write pass spends chasing a merge chain before failing to redelivery. */
const REDIRECT_MAX_ATTEMPTS = 3

const FLUSH_WAIT_ROUND_MS = 1_000

const FLUSH_RETRY_CODES = new Set([Code.Unavailable, Code.DeadlineExceeded, Code.Canceled, Code.Aborted])

function isTransientTransportError(error: unknown): error is ConnectError & { isRetriable: true } {
    return (
        error instanceof ConnectError &&
        (error as { isRetriable?: boolean }).isRetriable === true &&
        FLUSH_RETRY_CODES.has(error.code)
    )
}

/** A redirect failure that already incremented its own flush outcome. */
class CountedRedirectError extends Error {}

/** Stops a lane between segments once the flush's transient retry budget is spent. */
class TransientBudgetSpentError extends Error {}

interface WritePass {
    deferrals: number
    fenced: number
    transientFailures: number
}

/** Spans the rounds of one flush, so a retry round cannot restart the budget. */
interface TransientRetryBudget {
    disabled: boolean
    expiresAt?: number
    lastError?: unknown
    transportRecovered?: boolean
}

interface CapturedLane {
    personKey: string
    entry: OpsLaneEntry
    segments: number
}

interface OpsLaneEntry {
    teamId: number
    personId: string
    distinctId: string
    /** Folded ops; a new segment starts only when foldOps cannot represent the composition. */
    segments: EventOps[]
    /** Set while a flush is writing this entry's leading segments; folds arriving meanwhile start a new segment. */
    inFlight?: boolean
    /** Settles when the current direct write finishes, so a merge can await a write already on the wire. */
    directWriteSettled?: Promise<void>
    /** Resolves `directWriteSettled`; armed with it at claim time. */
    settleWrite?: () => void
    /** Set when a shadow-mode release abandoned this entry mid-write; the settle sheds it once unreferenced. */
    abandoned?: boolean
    /** Set while the person is unknown here; the flush resolves the distinct id before writing. */
    unresolved?: boolean
    /** When the lane was held, epoch ms; bounds how long an id nobody owns yet keeps its ops. */
    heldSince?: number
    /** When a flush last asked identity who owns the lane's id, epoch ms. */
    lastResolvedAt?: number
}

/** The lane for a distinct id with no known person; a numeric person id never starts with '?'. */
function heldLaneKey(teamId: number, distinctId: string): string {
    return `${teamId}:?${distinctId}`
}

/**
 * How long a held lane outlives flushes that find nobody owning its id. The
 * owner usually appears when another pod's shadow merge finishes, and that
 * merge may itself have been deferred to its pod's flush, so the window is
 * the ceiling one shadow verb may take rather than one flush.
 */
const HELD_LANE_MAX_AGE_MS = 60_000

/** How soon after one answer a flush may ask again who owns a held lane's id. */
const HELD_RESOLVE_INTERVAL_MS = 5_000

/**
 * The most held lanes one store keeps. Expired lanes stay through an identity outage so the first resolve after it
 * can place them, so this bound is what keeps the outage from growing memory; past it the earliest-held lane is shed.
 */
export const HELD_LANES_LIMIT = 10_000

// Past the limit the earliest op id is forgotten, and a retry of that op can then settle locally and leave an
// open saga to the lifecycle sweeper.
const NO_VERDICT_MERGE_OPS_LIMIT = 10_000

function pruneMarks(marks: Map<string, number>, oldestRead: number): void {
    for (const [key, seq] of marks) {
        if (seq > oldestRead) {
            return
        }
        marks.delete(key)
    }
}

/**
 * The personhog person store: resolution and creation through the identity
 * service, person state through the leader's strong reads, and property
 * updates buffered as per-person lanes of folded ops the leader resolves
 * authoritatively. The cache holds BatchWritingPersonsCache's coherence
 * grade: a merge purges local state rather than repairing it, and a stale
 * view self-heals through the leader's tombstone redirect and re-reads.
 */
export class PersonhogPersonsStore implements PersonsStore {
    readonly backend = 'personhog' as const

    private options: PersonhogPersonsStoreOptions
    /**
     * Folded ops, one entry per person, keyed by `${teamId}:${personId}` and
     * shared across batches so one writer owns each person.
     */
    private entries: Map<string, OpsLaneEntry> = new Map()
    /** Person keys each open batch references, for the release refcount. */
    private batchEntryKeys: Map<number, Set<string>> = new Map()
    /**
     * Batches with a prefetch still in flight; a response landing after its
     * batch released must not record for a batch nothing can release again.
     */
    private prefetchingBatches: Set<number> = new Set()
    /** Keys of the held lanes still waiting for an owner, earliest hold first. */
    private heldLaneOrder: Set<string> = new Set()
    /** Prefetches still resolving, by distinct key. */
    private pendingPrefetches: Map<string, Promise<void>> = new Map()

    // The cache mirrors BatchWritingPersonsCache structure for structure,
    // with two differences the names carry: `projections` holds a whole
    // projected person rather than a PersonUpdate diff (the diffs live in
    // the lanes as raw ops for the leader), and `resolutions` is tri-state
    // (person key, null for known-absent, missing for never-resolved).

    /** ↔ distinctIdToPersonId. `${teamId}:${distinctId}` to a person key, or null for known-absent. */
    private resolutions: Map<string, string | null> = new Map()
    /**
     * ↔ personUpdateCache. The projected person per `${teamId}:${personId}`:
     * the last update-grade service answer with the lanes' folded ops
     * applied in place.
     */
    private projections: Map<string, InternalPerson> = new Map()
    /**
     * ↔ personCheckCache, keyed by person rather than distinct id.
     * Identity-resolve documents for repeat checking reads, kept apart so
     * the update path never trusts a document that lags the leader.
     */
    private personCheckCache: Map<string, InternalPerson> = new Map()
    /** ↔ batchDistinctKeys. Distinct keys each open batch referenced. */
    private batchDistinctKeys: Map<number, Set<string>> = new Map()
    /** ↔ distinctKeyRefCount. Batches per distinct key; zero at release evicts the key. */
    private distinctKeyRefCount: Map<string, number> = new Map()
    private purgeSeq = 0
    private nextRead = 0
    private readsInFlight: Map<number, number> = new Map()
    private purgedDistinctKeys: Map<string, number> = new Map()
    private purgedPersonKeys: Map<string, number> = new Map()
    private purgedTeams: Map<string, number> = new Map()
    /**
     * Op ids of merge calls with no verdict: at identity now, or ended without one. Such a call can have its saga
     * past the step that repoints the mappings, where the merged ids already share one person while the op is still
     * open. Only a call under the same op id resumes that op, so a merge under a remembered op id goes to identity.
     */
    private noVerdictMergeOps: Set<string> = new Set()
    private settlesSamePersonMerges: ValueMatcher<number>

    /** Serializes flush passes; see flush(). */
    private flushChain: Promise<void> = Promise.resolve()
    private transientBudgetSpent = false
    /** Total lane wait per flush, derived in the constructor from the transport retry budget. */
    private flushWaitBudgetMs: number
    private fenceWaitBudgetMs: number

    constructor(
        private repository: PersonHogPersonWriteRepository,
        options?: Partial<PersonhogPersonsStoreOptions>
    ) {
        this.options = { ...DEFAULT_OPTIONS, ...options }
        this.settlesSamePersonMerges = buildIntegerMatcher(this.options.settleSamePersonMergesTeamAllowlist, true)
        // A bad limit would fail every merge, or strand claimed lanes when
        // pLimit rejects it mid-flush; startup is where both fail usefully.
        if (!Number.isInteger(this.options.syncMergeMoveLimit) || this.options.syncMergeMoveLimit < 1) {
            throw new Error(
                `PERSONHOG_SYNC_MERGE_MOVE_LIMIT must be an integer >= 1, got ${this.options.syncMergeMoveLimit}`
            )
        }
        if (!Number.isInteger(this.options.maxConcurrentUpdates) || this.options.maxConcurrentUpdates < 1) {
            throw new Error(
                `PERSONHOG_STORE_MAX_CONCURRENT_UPDATES must be an integer >= 1, got ${this.options.maxConcurrentUpdates}`
            )
        }
        if (!Number.isInteger(this.options.requestTimeoutMs) || this.options.requestTimeoutMs < 1) {
            throw new Error(`PERSONHOG_TIMEOUT_MS must be an integer >= 1, got ${this.options.requestTimeoutMs}`)
        }
        if (!Number.isInteger(this.options.mergeTimeoutMs) || this.options.mergeTimeoutMs < 1) {
            throw new Error(`PERSONHOG_MERGE_TIMEOUT_MS must be an integer >= 1, got ${this.options.mergeTimeoutMs}`)
        }
        if (
            !Number.isInteger(this.options.flushTransientRetryBudgetMs) ||
            this.options.flushTransientRetryBudgetMs < 0
        ) {
            throw new Error(
                `PERSONHOG_STORE_FLUSH_TRANSIENT_RETRY_BUDGET_MS must be an integer >= 0, got ${this.options.flushTransientRetryBudgetMs}`
            )
        }
        // A flush waits out a claimed lane rather than failing past it. The
        // wait outlasts one write's full transport retry budget, derived
        // rather than chosen so the two cannot drift apart; a holder writing
        // a deeper lane can still exhaust it, and that flush fails to
        // redelivery instead of acking over unwritten ops.
        this.flushWaitBudgetMs =
            (TRANSPORT_MAX_RETRIES + 1) * this.options.requestTimeoutMs + TRANSPORT_MAX_BACKOFF_MS + FLUSH_WAIT_ROUND_MS
        // A merge saga holds its source's fence until it completes, and the
        // merge call's timeout already outlasts one saga drive, so a fenced
        // lane waits as long as a merge caller does.
        this.fenceWaitBudgetMs = Math.max(this.flushWaitBudgetMs, this.options.mergeTimeoutMs)
    }

    forBatch(batchId: number): PersonsStoreForBatch {
        return new BatchBoundPersonsStore(this, batchId)
    }

    private beginRead(): number {
        const read = this.nextRead++
        this.readsInFlight.set(read, this.purgeSeq)
        return read
    }

    private endRead(read: number): void {
        this.readsInFlight.delete(read)
        const oldest = this.readsInFlight.values().next()
        if (oldest.done) {
            this.purgedDistinctKeys.clear()
            this.purgedPersonKeys.clear()
            this.purgedTeams.clear()
            return
        }
        pruneMarks(this.purgedDistinctKeys, oldest.value)
        pruneMarks(this.purgedPersonKeys, oldest.value)
        pruneMarks(this.purgedTeams, oldest.value)
    }

    private fencePurge(distinctKeys: Iterable<string>, personKeys: Iterable<string>): void {
        if (this.readsInFlight.size === 0) {
            return
        }
        const seq = ++this.purgeSeq
        for (const key of distinctKeys) {
            this.purgedDistinctKeys.delete(key)
            this.purgedDistinctKeys.set(key, seq)
        }
        for (const key of personKeys) {
            this.purgedPersonKeys.delete(key)
            this.purgedPersonKeys.set(key, seq)
        }
    }

    /** A merge without a full verdict can have destroyed a person the store cannot name, so it marks the team. */
    private fenceTeam(teamId: number): void {
        if (this.readsInFlight.size === 0) {
            return
        }
        const team = String(teamId)
        this.purgedTeams.delete(team)
        this.purgedTeams.set(team, ++this.purgeSeq)
    }

    private purgedSince(read: number, distinctKey: string, personKey: string | null): boolean {
        const began = this.readsInFlight.get(read)
        // The marks a read needs are pruned when the read ends, so an ended read cannot prove that its answer is fresh.
        if (began === undefined) {
            return true
        }
        const team = distinctKey.slice(0, distinctKey.indexOf(':'))
        return (
            (this.purgedTeams.get(team) ?? -1) > began ||
            (this.purgedDistinctKeys.get(distinctKey) ?? -1) > began ||
            (personKey !== null && (this.purgedPersonKeys.get(personKey) ?? -1) > began)
        )
    }

    /** Shallow: callers may replace fields, but never edit properties in place. */
    private snapshot(person: InternalPerson): InternalPerson
    private snapshot(person: InternalPerson | null): InternalPerson | null
    private snapshot(person: InternalPerson | null): InternalPerson | null {
        return person === null ? null : { ...person }
    }

    /**
     * Undefined on miss. The update grade insists on a projection, whose
     * lineage is the leader's; check also accepts an identity document.
     */
    private getCachedPerson(
        teamId: number,
        distinctId: string,
        grade: 'check' | 'update'
    ): InternalPerson | null | undefined {
        const personKey = this.resolutions.get(`${teamId}:${distinctId}`)
        if (personKey === undefined) {
            return undefined
        }
        if (personKey === null) {
            return null
        }
        const projection = this.projections.get(personKey)
        if (projection !== undefined) {
            return this.snapshot(projection)
        }
        if (grade === 'check') {
            const checkDocument = this.personCheckCache.get(personKey)
            if (checkDocument !== undefined) {
                return this.snapshot(checkDocument)
            }
        }
        return undefined
    }

    /**
     * An edge moving off a person takes that person's documents with it:
     * over-eviction costs a re-read, an unnamed document is never freed.
     */
    private setDistinctIdToPersonId(distinctKey: string, personKey: string | null): void {
        const previous = this.resolutions.get(distinctKey)
        if (previous != null && previous !== personKey) {
            this.projections.delete(previous)
            this.personCheckCache.delete(previous)
        }
        this.resolutions.set(distinctKey, personKey)
    }

    /** Records this batch's reference to a distinct key for the release refcount. */
    private trackBatchEntry(batchId: number, distinctKey: string): void {
        let keys = this.batchDistinctKeys.get(batchId)
        if (!keys) {
            keys = new Set()
            this.batchDistinctKeys.set(batchId, keys)
        }
        if (!keys.has(distinctKey)) {
            keys.add(distinctKey)
            this.distinctKeyRefCount.set(distinctKey, (this.distinctKeyRefCount.get(distinctKey) ?? 0) + 1)
        }
    }

    /**
     * Frees an edge whose last batch released, and the mapped person's
     * documents with it; a sibling id still naming the person pays one
     * re-read, as under the Postgres cache.
     */
    private evictDistinctKey(distinctKey: string): void {
        const personKey = this.resolutions.get(distinctKey)
        if (personKey === undefined) {
            return
        }
        this.resolutions.delete(distinctKey)
        // A dirty lane keeps its documents; the Postgres cache defers this
        // eviction too.
        if (personKey !== null && !this.entries.get(personKey)?.segments.length) {
            this.projections.delete(personKey)
            this.personCheckCache.delete(personKey)
        }
    }

    /**
     * Strictly-newer wins on the version: reads can be delivered out of
     * order, and a projection carries folded ops an equal-version leader
     * document does not, so it must not roll them back.
     */
    private setCachedPersonForUpdate(personKey: string, doc: InternalPerson): void {
        const existing = this.projections.get(personKey)
        if (
            existing !== undefined &&
            typeof doc.version === 'number' &&
            typeof existing.version === 'number' &&
            doc.version <= existing.version
        ) {
            return
        }
        this.projections.set(personKey, this.snapshot(doc))
    }

    /** Any lane keeps its unsent ops; the next reader re-reads. */
    private clearPersonCacheForPersonId(personKey: string, reason: string): void {
        if (this.projections.delete(personKey)) {
            personhogStoreCachePurgeCounter.inc({ reason })
        }
        this.personCheckCache.delete(personKey)
    }

    /** The edge goes; the next touch re-resolves through identity. */
    private removeDistinctIdFromCache(teamId: number, distinctId: string, reason: string): void {
        if (this.resolutions.delete(`${teamId}:${distinctId}`)) {
            personhogStoreCachePurgeCounter.inc({ reason })
        }
    }

    /**
     * The persons' documents and every sibling id, named by the caller or
     * not — one pass over the resolutions however many persons the merge
     * touched.
     */
    private clearAllCachesForPersonIds(personKeys: Set<string>, reason: string): string[] {
        const siblings: string[] = []
        for (const [distinctKey, mapped] of this.resolutions) {
            if (mapped !== null && personKeys.has(mapped)) {
                this.resolutions.delete(distinctKey)
                siblings.push(distinctKey)
                personhogStoreCachePurgeCounter.inc({ reason })
            }
        }
        for (const personKey of personKeys) {
            this.clearPersonCacheForPersonId(personKey, reason)
        }
        return siblings
    }

    private cacheFetchedPerson(
        teamId: number,
        distinctId: string,
        fetched: InternalPerson | null,
        batchId: number,
        options: {
            grade: 'check' | 'update'
            read: number
            fillOnly?: boolean
            onOutcome?: (outcome: CacheFillOutcome) => void
        }
    ): InternalPerson | null {
        const distinctKey = `${teamId}:${distinctId}`
        if (this.purgedSince(options.read, distinctKey, fetched === null ? null : `${teamId}:${fetched.id}`)) {
            options.onOutcome?.('stale_generation')
            // A cached absence this answer contradicts is wrong even when the answer is not installed.
            if (fetched !== null && this.resolutions.get(distinctKey) === null) {
                this.resolutions.delete(distinctKey)
            }
            return this.snapshot(fetched)
        }
        if (fetched === null) {
            // A stale absence must not overwrite presence; a live mapping
            // stands and serves its best available view.
            const existing = this.resolutions.get(distinctKey)
            options.onOutcome?.(existing === undefined ? 'cached_absent' : 'already_resolved')
            if (existing === undefined || existing === null) {
                this.setDistinctIdToPersonId(distinctKey, null)
                this.trackBatchEntry(batchId, distinctKey)
            }
            return existing != null ? (this.getCachedPerson(teamId, distinctId, options.grade) ?? null) : null
        }
        const personKey = `${teamId}:${fetched.id}`
        // A fill-only response can be arbitrarily late: it must not move a
        // standing edge, and it only fills a hole, because a standing
        // projection carries folds it cannot know about.
        const standingEdge = this.resolutions.get(distinctKey)
        if (options.fillOnly && standingEdge !== undefined) {
            const fills = standingEdge === personKey && !this.projections.has(personKey)
            options.onOutcome?.(fills ? 'filled' : 'already_resolved')
            if (fills) {
                this.setCachedPerson(personKey, fetched, options.grade)
            }
            return standingEdge !== null ? (this.getCachedPerson(teamId, distinctId, options.grade) ?? null) : null
        }
        options.onOutcome?.('cached_found')
        this.setDistinctIdToPersonId(distinctKey, personKey)
        this.trackBatchEntry(batchId, distinctKey)
        this.setCachedPerson(personKey, fetched, options.grade)
        return this.getCachedPerson(teamId, distinctId, options.grade) ?? this.snapshot(fetched)
    }

    private setCachedPerson(personKey: string, doc: InternalPerson, grade: 'check' | 'update'): void {
        if (grade === 'update') {
            this.setCachedPersonForUpdate(personKey, doc)
            return
        }
        // A projection is at least as fresh as any identity answer.
        if (!this.projections.has(personKey)) {
            this.personCheckCache.set(personKey, this.snapshot(doc))
        }
    }

    /** Identity's answer without properties, for reads the leader cannot serve. */
    private identityDocument(identity: PersonIdentity): InternalPerson {
        return { ...identity, properties: {} }
    }

    private resolveDistinctIds(
        site: ResolveSite,
        keys: DistinctIdKey[]
    ): ReturnType<PersonHogPersonWriteRepository['resolvePersonsByDistinctIds']> {
        personResolveKeysPerCallHistogram.observe({ backend: this.backend, site }, keys.length)
        return this.repository.resolvePersonsByDistinctIds(keys, CALLER_TAG)
    }

    private resolvePersonIds(
        site: ResolveSite,
        keys: DistinctIdKey[]
    ): ReturnType<PersonHogPersonWriteRepository['resolvePersonIdsByDistinctIds']> {
        personResolveKeysPerCallHistogram.observe({ backend: this.backend, site }, keys.length)
        return this.repository.resolvePersonIdsByDistinctIds(keys, CALLER_TAG)
    }

    /** Resolves through identity and serves its answer directly, saving the leader hop. */
    async fetchForChecking(teamId: number, distinctId: string, batchId: number): Promise<InternalPerson | null> {
        const cached = this.getCachedPerson(teamId, distinctId, 'check')
        if (cached !== undefined) {
            return cached
        }
        // A prefetch still resolving this id answers it; resolving alone would duplicate that call.
        const pending = this.pendingPrefetches.get(`${teamId}:${distinctId}`)
        if (pending) {
            await pending
            const prefetched = this.getCachedPerson(teamId, distinctId, 'check')
            if (prefetched !== undefined) {
                return prefetched
            }
        }
        const read = this.beginRead()
        try {
            const [resolved] = await this.resolveDistinctIds('fetch_for_checking', [{ teamId, distinctId }])
            const document = resolved?.person ? this.identityDocument(resolved.person) : null
            return this.cacheFetchedPerson(teamId, distinctId, document, batchId, { grade: 'check', read })
        } finally {
            this.endRead(read)
        }
    }

    /** Identity resolves the distinct id, then the leader supplies the freshest document. */
    async fetchForUpdate(teamId: number, distinctId: string, batchId: number): Promise<InternalPerson | null> {
        const cached = this.getCachedPerson(teamId, distinctId, 'update')
        if (cached !== undefined) {
            return cached
        }
        // As in fetchForChecking: the prefetch caches an update-grade answer.
        const pending = this.pendingPrefetches.get(`${teamId}:${distinctId}`)
        if (pending) {
            await pending
            const prefetched = this.getCachedPerson(teamId, distinctId, 'update')
            if (prefetched !== undefined) {
                return prefetched
            }
        }
        const read = this.beginRead()
        try {
            const distinctKey = `${teamId}:${distinctId}`
            const edge = this.resolutions.get(distinctKey)
            if (edge != null) {
                // The edge is trusted but only a checking read backs it, which
                // lags the leader; the update path pays one leader read.
                const person = await this.repository.fetchPersonById(
                    teamId,
                    edge.slice(edge.indexOf(':') + 1),
                    CALLER_TAG
                )
                if (person !== null) {
                    return this.cacheFetchedPerson(teamId, distinctId, person, batchId, { grade: 'update', read })
                }
                // The leader no longer holds this person; identity decides where the id lives now. A purge or a newer
                // read during the leader read owns the entry, so only the edge this read found is removed.
                if (!this.purgedSince(read, distinctKey, edge) && this.resolutions.get(distinctKey) === edge) {
                    this.clearPersonCacheForPersonId(edge, 'stale_write_answer')
                    this.resolutions.delete(distinctKey)
                }
            }
            const [resolved] = await this.resolveDistinctIds('fetch_for_update', [{ teamId, distinctId }])
            if (!resolved?.person) {
                return this.cacheFetchedPerson(teamId, distinctId, null, batchId, { grade: 'update', read })
            }
            const person = await this.repository.fetchPersonById(teamId, resolved.person.id, CALLER_TAG)
            if (person === null) {
                // The person died mid-call; serve identity's answer rather than cache an absence.
                this.clearPersonCacheForPersonId(`${teamId}:${resolved.person.id}`, 'stale_write_answer')
                return this.identityDocument(resolved.person)
            }
            return this.cacheFetchedPerson(teamId, distinctId, person, batchId, { grade: 'update', read })
        } finally {
            this.endRead(read)
        }
    }

    private purgeExtraDistinctIds(teamId: number, extraDistinctIds: { distinctId: string }[] | undefined): void {
        if (!extraDistinctIds?.length) {
            return
        }
        for (const { distinctId } of extraDistinctIds) {
            this.removeDistinctIdFromCache(teamId, distinctId, 'extra_distinct_id')
        }
        this.fencePurge(
            extraDistinctIds.map(({ distinctId }) => `${teamId}:${distinctId}`),
            []
        )
    }

    async createPerson(
        createdAt: DateTime,
        properties: Properties,
        teamId: number,
        _isUserId: number | null,
        isIdentified: boolean,
        _uuid: string,
        primaryDistinctId: { distinctId: string; version?: number },
        extraDistinctIds: { distinctId: string; version?: number }[] | undefined,
        _tx: PersonRepositoryTransaction | undefined,
        batchId: number
    ): Promise<CreatePersonResult> {
        const read = this.beginRead()
        try {
            const createResult = await this.repository.getOrCreatePersonByDistinctId(
                {
                    teamId,
                    distinctId: primaryDistinctId.distinctId,
                    extraDistinctIds: extraDistinctIds?.map(({ distinctId }) => distinctId),
                    eventName: CREATE_EVENT_NAME,
                    setProperties: properties,
                    createdAtMs: createdAt.toMillis(),
                    isIdentified,
                },
                CALLER_TAG
            )
            const { created } = createResult
            this.purgeExtraDistinctIds(teamId, extraDistinctIds)
            let person: InternalPerson
            if (createResult.created) {
                person = createResult.person
            } else {
                // A null means the person died mid-call, and the redirect heals
                // any ops folded onto identity's answer.
                const identity = createResult.person
                const leaderDoc = await this.repository.fetchPersonById(teamId, identity.id, CALLER_TAG)
                if (leaderDoc === null) {
                    this.clearPersonCacheForPersonId(`${teamId}:${identity.id}`, 'stale_write_answer')
                    return { success: true, person: this.identityDocument(identity), messages: [], created }
                }
                person = leaderDoc
            }
            const recorded = this.cacheFetchedPerson(teamId, primaryDistinctId.distinctId, person, batchId, {
                grade: 'update',
                read,
            })
            // No messages: the identity service publishes its own on creation.
            return { success: true, person: recorded ?? this.snapshot(person), messages: [], created }
        } finally {
            this.endRead(read)
        }
    }

    async applyEventOps(
        person: InternalPerson,
        ops: EventOps,
        distinctId: string,
        batchId: number
    ): Promise<[InternalPerson, PersonMessage[]]> {
        // The denylist gates property writes only: a denied op still
        // advances identity and last-seen, matching the Postgres store.
        if (ops.denied && ops.isIdentified === undefined && ops.lastSeenAtMs === undefined) {
            return [person, []]
        }
        const read = this.beginRead()
        try {
            const target = await this.personNow(person, distinctId, batchId)
            return this.foldEventOps(target, ops, distinctId, batchId, read)
        } finally {
            this.endRead(read)
        }
    }

    /** The person this id belongs to now: a merge may have destroyed the caller's copy. */
    private async personNow(person: InternalPerson, distinctId: string, batchId: number): Promise<InternalPerson> {
        const resolved = this.getCachedPerson(person.team_id, distinctId, 'check')
        if (resolved) {
            return resolved
        }
        // An edge naming somebody else is the newer truth; one read
        // settles it, and a wrong fold heals through the redirect anyway.
        const edge = this.resolutions.get(`${person.team_id}:${distinctId}`)
        if (edge == null || edge === `${person.team_id}:${person.id}`) {
            return person
        }
        await this.fetchForUpdate(person.team_id, distinctId, batchId)
        return this.getCachedPerson(person.team_id, distinctId, 'check') ?? person
    }

    private foldEventOps(
        person: InternalPerson,
        ops: EventOps,
        distinctId: string,
        batchId: number,
        read: number
    ): [InternalPerson, PersonMessage[]] {
        // The caller's view, matching what Postgres would apply; the
        // leader's application at flush is the authoritative one.
        const refined = refineEventOps(ops, person.properties ?? {}, this.options.updateAllProperties, false)
        const [projected] = applyEventPropertyUpdates(refined, person)
        const scalarUpdates = computeOpsScalarUpdates(ops, projected)
        Object.assign(projected, scalarUpdates)

        const personKey = `${person.team_id}:${person.id}`
        this.referenceEntry(batchId, personKey)
        const existing = this.entries.get(personKey)
        if (!existing) {
            this.entries.set(personKey, {
                teamId: person.team_id,
                personId: person.id,
                distinctId,
                segments: [ops],
            })
        } else {
            this.appendSegment(existing, ops)
        }
        // Replaces the projection outright. A purge during personNow's read
        // outdates the view; the install declines and the next touch
        // re-resolves, while the lane keeps the ops.
        if (!this.purgedSince(read, `${person.team_id}:${distinctId}`, personKey)) {
            this.projections.set(personKey, projected)
            this.setDistinctIdToPersonId(`${person.team_id}:${distinctId}`, personKey)
            this.trackBatchEntry(batchId, `${person.team_id}:${distinctId}`)
        }
        return [this.snapshot(projected), []]
    }

    private appendSegment(entry: OpsLaneEntry, ops: EventOps): void {
        const last = entry.segments.length - 1
        const lastSegment = entry.segments[last]
        // Folding into a segment already on the wire would change the
        // payload underneath the write or lose this event.
        const folded = lastSegment === undefined || entry.inFlight ? null : foldOps(lastSegment, ops)
        if (folded === null) {
            entry.segments.push(ops)
        } else {
            entry.segments[last] = folded
        }
    }

    /**
     * Buffers ops for a distinct id this store cannot resolve yet, such as
     * one another pod attached to a person whose shadow merge has not
     * finished. Each flush resolves the id through identity and writes to
     * its owner once there is one; an id nobody owns for the whole hold
     * window drops its ops, counted, rather than wait on a person that may
     * never come.
     */
    holdEventOps(teamId: number, distinctId: string, ops: EventOps, batchId: number): void {
        if (ops.denied && ops.isIdentified === undefined && ops.lastSeenAtMs === undefined) {
            return
        }
        const laneKey = heldLaneKey(teamId, distinctId)
        this.referenceEntry(batchId, laneKey)
        const existing = this.entries.get(laneKey)
        if (!existing) {
            this.entries.set(laneKey, {
                teamId,
                personId: '',
                distinctId,
                segments: [ops],
                unresolved: true,
                heldSince: Date.now(),
            })
            this.trackHeldLane(laneKey)
            return
        }
        // Ops held into a lane a flush emptied are a new hold, resolved afresh: the owner a past flush found may
        // have changed since. A lane mid-write keeps its owner for what follows its in-flight segments.
        if (existing.segments.length === 0 && !existing.inFlight) {
            existing.unresolved = true
            existing.heldSince = Date.now()
            existing.lastResolvedAt = undefined
            this.trackHeldLane(laneKey)
        }
        this.appendSegment(existing, ops)
    }

    /** Records a new hold as the latest, then sheds the earliest-held lanes past the cap, counted. */
    private trackHeldLane(laneKey: string): void {
        this.heldLaneOrder.delete(laneKey)
        this.heldLaneOrder.add(laneKey)
        for (const oldest of this.heldLaneOrder) {
            if (this.heldLaneOrder.size <= HELD_LANES_LIMIT) {
                return
            }
            this.heldLaneOrder.delete(oldest)
            const entry = this.entries.get(oldest)
            // A key whose lane resolved or went since is only removed.
            if (!entry?.unresolved || entry.segments.length === 0) {
                continue
            }
            personhogStoreFlushCounter.inc({ outcome: 'held_dropped_limit' })
            entry.segments.length = 0
            if (!this.entryHeldByAnyBatch(oldest)) {
                this.entries.delete(oldest)
            }
        }
    }

    /** Whether ops held for this distinct id are still unwritten; later ops for the id must queue behind them. */
    hasHeldOps(teamId: number, distinctId: string): boolean {
        return (this.entries.get(heldLaneKey(teamId, distinctId))?.segments.length ?? 0) > 0
    }

    /** A held lane still inside its window outlives the batch release and the shed. */
    private heldLaneAlive(entry: OpsLaneEntry): boolean {
        return entry.unresolved === true && Date.now() - (entry.heldSince ?? 0) < HELD_LANE_MAX_AGE_MS
    }

    /**
     * Runs the identity service's merge saga. Any verdict purges local
     * state for the merge's persons rather than repairing it; a call with
     * no verdict purges the same set and throws for the caller's bounded
     * retries. For a team on settleSamePersonMergesTeamAllowlist, a merge
     * whose ids already share one person is answered here and purges
     * nothing.
     */
    async mergePersons(request: MergePersonsRequest, _batchId: number): Promise<MergePersonsResult> {
        const { teamId } = request
        const moveLimit = moveLimitFor(request.mergeMode, this.options.syncMergeMoveLimit)
        const opId = mergeOpIdFromRequest(
            teamId,
            request.eventUuid,
            request.targetDistinctId,
            request.sources.map((source) => source.distinctId),
            moveLimit
        )
        const namedIds = [request.targetDistinctId, ...request.sources.map((source) => source.distinctId)]
        // A stale edge can name a person the fresh resolve no longer
        // sees, and its lane still needs draining.
        const believed = namedIds
            .map((distinctId) => this.resolutions.get(`${teamId}:${distinctId}`))
            .filter((personKey): personKey is string => personKey != null)
        let participants: Map<string, string | null>
        if (this.settlesSamePersonMerges(teamId)) {
            const read = this.beginRead()
            try {
                participants = await this.resolveMergeParticipants(teamId, namedIds)
                const settled = await this.settleSamePersonMerge(request, opId, believed, participants, read)
                if (settled !== null) {
                    return settled
                }
            } finally {
                this.endRead(read)
            }
        } else {
            participants = await this.resolveMergeParticipants(teamId, namedIds)
        }
        const affected = new Set<string>(believed)
        for (const personId of participants.values()) {
            if (personId !== null) {
                affected.add(`${teamId}:${personId}`)
            }
        }
        await this.drainLanesBeforeMerge(teamId, [...affected], opId)

        // Remembered before the call, so a second delivery under this op id also goes to identity while the call waits.
        this.rememberNoVerdictMerge(opId)
        let result
        try {
            result = await this.repository.mergePersons(
                {
                    teamId,
                    targetDistinctId: request.targetDistinctId,
                    sources: request.sources,
                    eventSet: request.eventOps.set,
                    eventSetOnce: request.eventOps.setOnce,
                    opId,
                    allowIdentifiedSources: request.allowIdentifiedSources,
                    moveLimit,
                    // The saga refuses a negative created_at and pre-1970
                    // events exist; floored here where the constraint lives.
                    createdAtMs: Math.max(0, request.createdAtMs),
                    // The raw event uuid, which the op id carries only as a
                    // one-way derivation; the saga stamps it on a birth.
                    creatorEventUuid: request.eventUuid,
                },
                CALLER_TAG
            )
        } catch (error) {
            // The saga may have run without answering; Postgres purges on
            // any merge throw too. Settled refusals get their own reason.
            const invalid = error instanceof ConnectError && error.code === Code.InvalidArgument
            const opIdReused =
                error instanceof ConnectError &&
                error.metadata.get(SEMANTIC_REFUSAL_METADATA_KEY) === SEMANTIC_REFUSAL_OP_ID_REUSED
            // Keyed on the header: a hop in between may remap the status code.
            const notApplied = error instanceof ConnectError ? error.metadata.get(NOT_APPLIED_METADATA_KEY) : null
            // Only a validation refusal or a not-applied answer proves that no saga ran against persons the store never saw.
            // A reused op id means that a different merge ran under this id, and this request does not name its persons.
            this.purgeAfterMerge(
                teamId,
                namedIds,
                affected,
                invalid || opIdReused ? 'merge_refused' : 'merge_no_verdict',
                !opIdReused && (invalid || notApplied !== null)
            )
            // A verdict: redelivery meets the same validation forever, so
            // it propagates raw rather than wedging the partition.
            if (invalid) {
                personhogStoreMergeCallFailedCounter.inc({ error: 'InvalidArgumentSettled' })
                throw error
            }
            // Deterministic and pre-durable, so raw. Keyed on the slug: a
            // refusal from a later saga step is a parked op, so it takes the
            // no-verdict path below, whose retries attach and resume it; if
            // they give up, the lifecycle sweeper settles it.
            if (opIdReused) {
                personhogStoreMergeCallFailedCounter.inc({ error: 'OpIdReusedSettled' })
                throw error
            }
            if (notApplied !== null) {
                const reason = /^[a-z0-9_-]{1,64}$/i.test(notApplied) ? notApplied : 'unknown'
                personhogStoreMergeCallFailedCounter.inc({ error: `not_applied_${reason}` })
                throw new PersonMergeNotAppliedError(
                    `personhog merge refused before it ran (${reason}): ${error.message}`,
                    reason,
                    error
                )
            }
            // No verdict, so an ack could lose the merge. Only the call is
            // wrapped, so a post-verdict bug surfaces as itself.
            personhogStoreMergeCallFailedCounter.inc({
                error:
                    error instanceof ConnectError
                        ? `connect_${Code[error.code] ?? error.code}`
                        : error instanceof Error
                          ? error.constructor.name
                          : 'unknown',
            })
            throw new PersonMergeCallFailedError(
                `personhog merge call failed with no verdict: ${error instanceof Error ? error.message : String(error)}`,
                error
            )
        }
        this.noVerdictMergeOps.delete(opId)
        for (const source of result.results) {
            personhogStoreMergeOutcomeCounter.inc({ outcome: source.outcome })
        }
        const purgedPersons = new Set<string>(affected)
        for (const source of result.results) {
            if (source.sourcePersonId != null) {
                purgedPersons.add(`${teamId}:${source.sourcePersonId}`)
            }
        }
        if (result.survivor) {
            purgedPersons.add(`${teamId}:${result.survivor.id}`)
        }
        // The saga names a destroyed person only on a merged source that carries a person id.
        const namesEveryPerson = result.results.every((source) =>
            source.outcome === 'merged'
                ? source.sourcePersonId != null && result.survivor != null
                : source.outcome !== 'error' && source.outcome !== 'unknown'
        )
        this.purgeAfterMerge(teamId, namedIds, purgedPersons, 'merge_verdict', namesEveryPerson)
        // A fold that skipped or failed to settle any source aborts to the
        // sequential path, where each event gets its own durability
        // decision. The trigger id marks a fold request, so a single-pair
        // fold aborts the same way instead of dodging every guard.
        if (isFoldRequest(request)) {
            const overLimit = result.results.some((source) => source.outcome === 'skipped_move_limit')
            const conflicted = result.results.some(
                (source) => source.outcome === 'skipped_conflict' || source.settled === false
            )
            const refused = result.results.some((source) => source.outcome === 'skipped_refused')
            // Error without a merged source can only be an abort, because
            // completion implies at least one source folded.
            const merged = result.results.some((source) => source.outcome === 'merged')
            const errored = !merged && result.results.some((source) => source.outcome === 'error')
            if (overLimit || conflicted || refused || errored) {
                return {
                    survivor: null,
                    results: [],
                    foldAborted: overLimit ? 'limit' : conflicted ? 'conflict' : refused ? 'refused' : 'error',
                }
            }
        }
        // A caller snapshot, never cached: the next touch re-reads.
        return {
            survivor: this.snapshot(await this.survivorWithProperties(teamId, result)),
            results: result.results,
        }
    }

    /**
     * Only a merge that folded a source answers the leader's document. A
     * settlement with no fold, such as an alias that attaches a new id, can
     * answer identity's own row, which has no properties. The event and the
     * projection its ops fold into build on the survivor, so a survivor
     * without properties stores an empty snapshot on every event until the
     * next purge. The leader read gets the real document. A read error
     * propagates to the merge service's retries, and the re-sent op id
     * settles the same way.
     */
    private async survivorWithProperties(teamId: number, result: MergeSagaResult): Promise<InternalPerson | null> {
        const { survivor } = result
        if (
            survivor === null ||
            Object.keys(survivor.properties ?? {}).length > 0 ||
            result.results.some((source) => source.outcome === 'merged')
        ) {
            return survivor
        }
        personhogStoreMergeSurvivorReadCounter.inc()
        // A null means the person died mid-call, and the redirect heals any ops folded onto identity's answer.
        return (await this.repository.fetchPersonById(teamId, survivor.id, CALLER_TAG)) ?? survivor
    }

    private rememberNoVerdictMerge(opId: string): void {
        // Added again as the latest, so the limit does not forget an op whose retries still fail.
        this.noVerdictMergeOps.delete(opId)
        this.noVerdictMergeOps.add(opId)
        if (this.noVerdictMergeOps.size > NO_VERDICT_MERGE_OPS_LIMIT) {
            const [earliest] = this.noVerdictMergeOps
            this.noVerdictMergeOps.delete(earliest)
        }
    }

    private laneHoldsOps(personKey: string): boolean {
        const lane = this.entries.get(personKey)
        return lane !== undefined && (lane.segments.length > 0 || lane.inFlight === true)
    }

    /** Returns null when identity must run the request. */
    private async settleSamePersonMerge(
        request: MergePersonsRequest,
        opId: string,
        believed: string[],
        participants: Map<string, string | null>,
        read: number
    ): Promise<MergePersonsResult | null> {
        const { teamId } = request
        const personId = participants.get(request.targetDistinctId)
        if (personId == null || request.sources.some((source) => participants.get(source.distinctId) !== personId)) {
            return null
        }
        if (this.noVerdictMergeOps.has(opId)) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_no_verdict_op' })
            return null
        }
        const personKey = `${teamId}:${personId}`
        const projection = this.projections.get(personKey)
        const document = projection ?? (await this.fetchSurvivorDocument(teamId, personId))
        if (document === null) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_survivor_unavailable' })
            return null
        }
        const distinctKeys = [...participants.keys()].map((distinctId) => `${teamId}:${distinctId}`)
        // A purge of one of these ids or of the person since the resolve went out means the answers above can
        // predate a change to their mappings. The full request ends in its own purge, which keeps the caller's
        // follow-up off a stale edge.
        if (distinctKeys.some((distinctKey) => this.purgedSince(read, distinctKey, personKey))) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_stale_generation' })
            return null
        }
        const edges = distinctKeys.map((distinctKey) => this.resolutions.get(distinctKey))
        // An edge that names another person, or a cached absence, is stale. Only the full request clears it:
        // the drain writes the lane the edge points at before identity runs, and the purge drops the entry
        // together with the reads in flight for it.
        if ([...believed, ...edges].some((edge) => edge !== undefined && edge !== personKey)) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_stale_edge' })
            return null
        }
        // A leader document lacks the ops the survivor's own lane holds.
        if (!this.projections.has(personKey) && this.laneHoldsOps(personKey)) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_unwritten_lane' })
            return null
        }
        // Read again: an event can install a projection that carries its ops while the leader read waits. A
        // document that no edge names is not cached, because nothing would evict it.
        if (!this.projections.has(personKey) && edges.includes(personKey)) {
            this.setCachedPersonForUpdate(personKey, document)
        }
        personhogStoreSamePersonMergeCounter.inc({ action: 'settled' })
        return {
            survivor: this.snapshot(this.projections.get(personKey) ?? document),
            results: request.sources.map((source) => ({
                sourceDistinctId: source.distinctId,
                outcome: 'noop_same_person',
                settled: true,
            })),
        }
    }

    private async fetchSurvivorDocument(teamId: number, personId: string): Promise<InternalPerson | null> {
        try {
            return await this.repository.fetchPersonById(teamId, personId, CALLER_TAG)
        } catch (error) {
            // The merge service reads a transport error out of mergePersons as identity's refusal of the merge
            // and acks the event with a warning. A failed read sends the merge to identity instead.
            logger.warn('survivor read failed for a same-person merge; the merge goes to identity', {
                team_id: teamId,
                person_id: personId,
                error: String(error),
            })
            return null
        }
    }

    /** One batched identity resolve of a merge's named ids, answering each id's person id, or null for no person. */
    private async resolveMergeParticipants(teamId: number, distinctIds: string[]): Promise<Map<string, string | null>> {
        let resolved
        try {
            resolved = await this.resolveDistinctIds(
                'merge_participants',
                distinctIds.map((distinctId) => ({ teamId, distinctId }))
            )
        } catch (error) {
            // Unwrapped it would reach the merge service's catch-all, which
            // acks the event with the merge lost.
            personhogStoreMergeDrainCounter.inc({ action: 'resolve_failed' })
            throw new PersonMergeCallFailedError(
                `personhog merge drain resolve failed: ${error instanceof Error ? error.message : String(error)}`,
                error
            )
        }
        return new Map(resolved.map((entry) => [entry.distinctId, entry.person?.id ?? null]))
    }

    /**
     * Writes every affected lane before the merge goes out, so buffered
     * source properties fold with source precedence, as Postgres reads
     * them through its cache.
     */
    private async drainLanesBeforeMerge(teamId: number, personKeys: string[], opId: string): Promise<void> {
        // Waiting out in-flight writers lets the drain capture their
        // lanes instead of skipping them.
        const inFlightWrites = personKeys
            .map((personKey) => this.entries.get(personKey)?.directWriteSettled)
            .filter((settled): settled is Promise<void> => settled !== undefined)
        if (inFlightWrites.length > 0) {
            await Promise.all(inFlightWrites)
        }
        const captured: CapturedLane[] = []
        for (const personKey of personKeys) {
            const entry = this.entries.get(personKey)
            if (!entry || entry.segments.length === 0) {
                continue
            }
            // A redirect owns the lane; its ops land after the merge.
            if (entry.inFlight) {
                personhogStoreMergeDrainCounter.inc({ action: 'lane_in_flight' })
                continue
            }
            this.claimForWrite(entry)
            captured.push({ personKey, entry, segments: entry.segments.length })
        }
        if (captured.length === 0) {
            return
        }
        const limit = pLimit(this.options.maxConcurrentUpdates)
        const outcomes = await Promise.allSettled(
            captured.map(({ personKey, entry, segments }) => limit(() => this.writeEntry(personKey, entry, segments)))
        )
        for (const outcome of outcomes) {
            if (outcome.status !== 'rejected') {
                continue
            }
            const error = outcome.reason
            if (error instanceof PersonhogFencedError) {
                // Our own fence is an interrupted delivery of this same
                // merge; the saga call resumes it per op id.
                if (error.fencingOpId === opId) {
                    personhogStoreMergeDrainCounter.inc({ action: 'lane_fenced_own' })
                    continue
                }
                // The claim-race boundary the Postgres merge throws; the
                // service drops with a warning.
                personhogStoreMergeDrainCounter.inc({ action: 'lane_claimed' })
                throw new PersonClaimedByLifecycleOpError(
                    `person held by lifecycle op ${error.fencingOpId ?? 'unknown'} during a merge drain`,
                    teamId
                )
            }
            // The typed wrapper reaches the merge service's bounded retries.
            throw new PersonMergeCallFailedError(
                `personhog pre-merge write failed: ${error instanceof Error ? error.message : String(error)}`,
                error
            )
        }
    }

    private purgeAfterMerge(
        teamId: number,
        distinctIds: string[],
        personKeys: Set<string>,
        reason: string,
        namesEveryPerson: boolean
    ): void {
        const siblings = this.clearAllCachesForPersonIds(personKeys, reason)
        for (const distinctId of distinctIds) {
            this.removeDistinctIdFromCache(teamId, distinctId, reason)
        }
        this.fencePurge([...siblings, ...distinctIds.map((distinctId) => `${teamId}:${distinctId}`)], personKeys)
        if (!namesEveryPerson) {
            this.fenceTeam(teamId)
        }
    }

    /** The leader enforces the size ceiling at admission; there is nothing to measure here. */
    personPropertiesSize(_personId: string, _teamId: number): Promise<number> {
        return Promise.resolve(0)
    }

    getFlushStats(): BatchWritingStoreFlushStats {
        return {
            dirtyEntryCount: [...this.entries.values()].filter((entry) => entry.segments.length > 0).length,
            referencedBatchCount: this.batchEntryKeys.size,
            cacheEntryCount: this.projections.size,
        }
    }

    /**
     * A direct diff update mapped onto the leader's folded-update RPC;
     * fields with no RPC counterpart fail loudly rather than dropping. This
     * path buffers nothing; a race with a merge bounces on the leader's
     * fence and the batch redelivers.
     */
    async updatePersonWithPropertiesDiffForUpdate(
        person: InternalPerson,
        propertiesToSet: Properties,
        propertiesToUnset: string[],
        otherUpdates: Partial<InternalPerson>,
        distinctId: string,
        batchId: number,
        forceUpdate?: boolean,
        _tx?: PersonRepositoryTransaction
    ): Promise<[InternalPerson, PersonMessage[], boolean]> {
        const unsupported = Object.keys(otherUpdates).filter((key) => key !== 'is_identified' && key !== 'last_seen_at')
        if (unsupported.length > 0) {
            // One count per field bounds the label by the schema.
            for (const field of unsupported) {
                personhogStoreUnsupportedFieldCounter.labels({ field }).inc()
            }
            throw new PersonhogUnsupportedFieldError(unsupported)
        }
        const read = this.beginRead()
        try {
            const { person: updated, updated: applied } = await this.repository.updatePersonProperties(
                {
                    teamId: person.team_id,
                    personId: person.id,
                    eventName: DIRECT_UPDATE_EVENT_NAME,
                    setProperties: propertiesToSet,
                    setOnceProperties: {},
                    unsetProperties: propertiesToUnset,
                    isIdentified: otherUpdates.is_identified === true ? true : undefined,
                    lastSeenAtMs: otherUpdates.last_seen_at?.toMillis(),
                    forceUpdate: forceUpdate ?? false,
                },
                CALLER_TAG
            )
            const personKey = `${person.team_id}:${person.id}`
            const distinctKey = `${person.team_id}:${distinctId}`
            if (!updated) {
                // A null document with the write applied means the leader moved
                // past what we held; without an applied write it is a no-op.
                if (applied) {
                    this.clearPersonCacheForPersonId(personKey, 'stale_write_answer')
                }
                return [person, [], false]
            }
            if (!this.purgedSince(read, distinctKey, personKey)) {
                this.setDistinctIdToPersonId(distinctKey, personKey)
                this.trackBatchEntry(batchId, distinctKey)
                this.setCachedPersonForUpdate(personKey, updated)
            }
            // No ClickHouse message: the leader's changelog is the person feed.
            return [this.snapshot(updated), [], false]
        } finally {
            this.endRead(read)
        }
    }

    /** Resolves and reads the batch's unresolved ids, caching what it finds. Never rejects. */
    private async prefetchUnresolved(
        unresolved: { teamId: number; distinctId: string; batchId: number }[]
    ): Promise<void> {
        for (const entry of unresolved) {
            this.prefetchingBatches.add(entry.batchId)
        }
        const read = this.beginRead()
        let tasks: Promise<void>[] = []
        try {
            const resolved = await this.resolvePersonIds(
                'prefetch',
                unresolved.map((entry) => ({ teamId: entry.teamId, distinctId: entry.distinctId }))
            )
            const limit = pLimit(this.options.maxConcurrentUpdates)
            tasks = resolved.map((entry, i) =>
                limit(async () => {
                    const { batchId } = unresolved[i]
                    // Caching for a released batch recreates its key
                    // set, and nothing ever releases it again.
                    if (!this.prefetchingBatches.has(batchId)) {
                        personhogStorePrefetchAnswerCounter.inc({ outcome: 'batch_released' })
                        return
                    }
                    if (entry.personId === null) {
                        this.cacheFetchedPerson(entry.teamId, entry.distinctId, null, batchId, {
                            grade: 'check',
                            read,
                            onOutcome: (outcome) => personhogStorePrefetchAnswerCounter.inc({ outcome }),
                        })
                        return
                    }
                    const person = await this.repository.fetchPersonById(entry.teamId, entry.personId, CALLER_TAG)
                    // Deleted or merged away; the update read resolves it.
                    if (!this.prefetchingBatches.has(batchId) || person === null) {
                        personhogStorePrefetchAnswerCounter.inc({
                            outcome: this.prefetchingBatches.has(batchId) ? 'leader_gone' : 'batch_released',
                        })
                        return
                    }
                    // Fill-only: this response raced everything the
                    // batch did since the request went out.
                    this.cacheFetchedPerson(entry.teamId, entry.distinctId, person, batchId, {
                        grade: 'update',
                        read,
                        fillOnly: true,
                        onOutcome: (outcome) => personhogStorePrefetchAnswerCounter.inc({ outcome }),
                    })
                })
            )
            await Promise.all(tasks)
        } catch (error) {
            // Counted because the degradation reads as latency.
            personhogStorePrefetchFailedCounter.inc()
            logger.warn('personhog prefetch failed; resolution falls back to first touch', { error })
            // The first failure releases the waiters, so that they do not wait for every remaining leader read.
            // The read stays open until those reads settle, because an answer that lands after it ends is never recorded.
            void Promise.allSettled(tasks).then(() => this.endRead(read))
            return
        }
        this.endRead(read)
    }

    /**
     * The update fetch's two-step done once for the whole batch, so
     * per-event processing hits the cache. Best-effort. The pipeline does
     * not await it, so reads of an id it covers wait for it instead of
     * resolving the id alone.
     */
    async prefetchPersons(teamDistinctIds: { teamId: number; distinctId: string; batchId: number }[]): Promise<void> {
        const seen = new Set<string>()
        const unresolved = teamDistinctIds.filter((entry) => {
            const key = `${entry.teamId}:${entry.distinctId}:${entry.batchId}`
            if (seen.has(key)) {
                return false
            }
            seen.add(key)
            return this.getCachedPerson(entry.teamId, entry.distinctId, 'check') === undefined
        })
        if (unresolved.length === 0) {
            return
        }
        const fetched = this.prefetchUnresolved(unresolved)
        const distinctKeys = unresolved.map((entry) => `${entry.teamId}:${entry.distinctId}`)
        const overlapping = distinctKeys.filter((distinctKey) => this.pendingPrefetches.has(distinctKey)).length
        if (overlapping > 0) {
            personhogStorePrefetchOverlappingKeysCounter.inc(overlapping)
        }
        for (const distinctKey of distinctKeys) {
            this.pendingPrefetches.set(distinctKey, fetched)
        }
        try {
            await fetched
        } finally {
            for (const distinctKey of distinctKeys) {
                if (this.pendingPrefetches.get(distinctKey) === fetched) {
                    this.pendingPrefetches.delete(distinctKey)
                }
            }
        }
    }

    /**
     * Writes the batch's folded lanes to the leader, one call per segment;
     * nothing publishes, because the leader's changelog is the person feed.
     * A missing person redirects to whatever its distinct id resolves to
     * now, and a person with no owner fails the flush so its redelivered
     * events re-resolve. A size rejection is counted and dropped because it
     * cannot succeed on retry. A lane fenced by a lifecycle op waits for the
     * fence to clear. Anything else fails the flush. Passes serialize.
     */
    async flush(): Promise<FlushResult[]> {
        const run = this.flushChain.then(() => this.flushPass())
        this.flushChain = run.then(
            () => undefined,
            () => undefined
        )
        return run
    }

    private async flushPass(): Promise<FlushResult[]> {
        // Success lets the batch ack, so the pass must not return while any
        // lane holds unwritten segments: claimed lanes are waited out and
        // rewritten, or the pass fails and the batch redelivers.
        let fenceSeen = false
        let deferredRounds = 0
        // A spent budget makes the consumer replay the batch on another worker. A later flush here, such as
        // the shutdown drain, must not retry, or its older write can land after the replay's newer one.
        const retryBudget: TransientRetryBudget = { disabled: this.transientBudgetSpent }
        for (;;) {
            const pass: WritePass = { deferrals: 0, fenced: 0, transientFailures: 0 }
            await this.writeEligibleLanes(pass, retryBudget)
            if (pass.transientFailures === 0) {
                retryBudget.transportRecovered = true
            }
            if (pass.deferrals === 0 && pass.transientFailures === 0) {
                // No FlushResults: the leader's changelog is the person
                // feed, so a flush publishes nothing.
                return []
            }
            if (pass.transientFailures > 0 && this.transientBudgetExpired(retryBudget)) {
                personhogStoreFlushCounter.inc({ outcome: 'transient_exhausted' })
                this.transientBudgetSpent = true
                throw retryBudget.lastError
            }
            fenceSeen ||= pass.fenced > 0
            const budgetMs = fenceSeen ? this.fenceWaitBudgetMs : this.flushWaitBudgetMs
            // Counts only deferred rounds, so transport retries do not spend the budget of a parked lane.
            if (pass.deferrals > 0 && deferredRounds++ * FLUSH_WAIT_ROUND_MS >= budgetMs) {
                if (pass.fenced > 0) {
                    personhogStoreFlushCounter.inc({ outcome: 'fence_exhausted' })
                    throw new Error(
                        `flush cannot complete: ${pass.fenced} lanes still fenced by a lifecycle op after ${budgetMs}ms`
                    )
                }
                personhogStoreFlushCounter.inc({ outcome: 'parked_exhausted' })
                throw new Error(
                    `flush cannot complete: ${pass.deferrals} lanes deferred behind writes that did not settle`
                )
            }
            // Bounded, so a wedged writer exhausts the rounds instead of
            // hanging the flush past the consumer's poll budget.
            const settles = [...this.entries.values()]
                .filter((entry) => entry.segments.length > 0)
                .map((entry) => entry.directWriteSettled)
                .filter((settled): settled is Promise<void> => settled !== undefined)
            let timer: NodeJS.Timeout | undefined
            try {
                // A redirect-owned deferral has no settle; the round still
                // waits out the timer rather than racing an empty set.
                const roundTimer = new Promise<void>((resolve) => {
                    timer = setTimeout(resolve, FLUSH_WAIT_ROUND_MS)
                })
                await (settles.length > 0 ? Promise.race([Promise.allSettled(settles), roundTimer]) : roundTimer)
            } finally {
                clearTimeout(timer)
            }
        }
    }

    private retriesTransportError(error: unknown, budget: TransientRetryBudget | undefined): boolean {
        return (
            budget !== undefined &&
            !budget.disabled &&
            this.options.flushTransientRetryBudgetMs > 0 &&
            isTransientTransportError(error)
        )
    }

    private transientBudgetExpired(budget: TransientRetryBudget): boolean {
        return !budget.transportRecovered && budget.expiresAt !== undefined && Date.now() >= budget.expiresAt
    }

    /**
     * Queued lanes check the budget here, so a long queue cannot outlive it.
     * A skipped lane counts as a failure, because a pass that counted nothing would ack the batch.
     */
    private async writeLaneWithinBudget(
        lane: CapturedLane,
        pass: WritePass,
        budget: TransientRetryBudget
    ): Promise<void> {
        if (this.transientBudgetExpired(budget)) {
            this.releaseWritten(lane.personKey, lane.entry)
            pass.transientFailures += 1
            return
        }
        const startedAt = Date.now()
        try {
            await this.writeEntry(lane.personKey, lane.entry, lane.segments, budget)
        } catch (error) {
            if (error instanceof TransientBudgetSpentError) {
                pass.transientFailures += 1
                return
            }
            if (!this.retriesTransportError(error, budget)) {
                throw error
            }
            // From the write's start, because the time the failing write took also holds the request open.
            budget.expiresAt ??= startedAt + this.options.flushTransientRetryBudgetMs
            budget.transportRecovered = false
            budget.lastError = error
            pass.transientFailures += 1
        }
    }

    private async writeEligibleLanes(pass: WritePass, retryBudget: TransientRetryBudget): Promise<void> {
        // Before the claim, so a held lane that resolves writes in this pass.
        await this.resolveHeldLanes()
        // No await in this block, so the claim snapshot is atomic.
        const captured: CapturedLane[] = []
        for (const [personKey, entry] of this.entries) {
            if (entry.segments.length === 0) {
                continue
            }
            // A held lane still without an owner waits for a later flush;
            // it is not a write the round loop should wait on.
            if (entry.unresolved) {
                continue
            }
            // Another writer holds the lane; the round loop waits it out.
            if (entry.inFlight) {
                pass.deferrals += 1
                continue
            }
            this.claimForWrite(entry)
            captured.push({ personKey, entry, segments: entry.segments.length })
        }
        const limit = pLimit(this.options.maxConcurrentUpdates)
        const outcomes = await Promise.allSettled(
            captured.map((lane) => limit(() => this.writeLaneWithinBudget(lane, pass, retryBudget)))
        )
        let failed: PromiseRejectedResult | undefined
        for (const outcome of outcomes) {
            if (outcome.status !== 'rejected') {
                continue
            }
            if (outcome.reason instanceof PersonhogFencedError) {
                pass.deferrals += 1
                pass.fenced += 1
                continue
            }
            failed ??= outcome
        }
        if (failed) {
            throw failed.reason
        }
    }

    /** Runs on every exit from a write; a mark left set would strand the ops. */
    private releaseWritten(personKey: string, entry: OpsLaneEntry): void {
        entry.inFlight = false
        entry.settleWrite?.()
        entry.settleWrite = undefined
        entry.directWriteSettled = undefined
        if (entry.segments.length > 0) {
            // The settle is the last hand holding an abandoned entry.
            if (
                entry.abandoned &&
                !this.heldLaneAlive(entry) &&
                !this.entryHeldByAnyBatch(personKey) &&
                this.entries.get(personKey) === entry
            ) {
                personhogStoreShadowShedCounter.inc(entry.segments.length)
                entry.segments.length = 0
                this.entries.delete(personKey)
                this.clearPersonCacheForPersonId(personKey, 'lane_retired')
            }
            return
        }
        // Identity-guarded: a stale finalizer must not retire a recreated entry.
        if (!this.entryHeldByAnyBatch(personKey) && this.entries.get(personKey) === entry) {
            this.entries.delete(personKey)
            // Evictions defer the document drop to a dirty lane; it lands here.
            this.clearPersonCacheForPersonId(personKey, 'lane_retired')
        }
    }

    /** Only the flush passes a retry budget, because only the flush writes a lane again. */
    private async writeEntry(
        personKey: string,
        entry: OpsLaneEntry,
        segments: number,
        retryBudget?: TransientRetryBudget
    ): Promise<void> {
        try {
            // What this pass owes; the array length is no substitute, since
            // folds arriving mid-redirect inflate it.
            const progress = { remaining: segments }
            // Every iteration writes the remainder, drops a unit, or
            // throws; the redirect budget fails a fast-merging lineage to
            // redelivery rather than chasing it forever.
            let viaRedirect = false
            let redirects = 0
            while (progress.remaining > 0) {
                try {
                    if (viaRedirect) {
                        if (await this.redirectToSurvivor(entry, progress, retryBudget)) {
                            personhogStoreFlushCounter.inc({ outcome: 'redirected' })
                        }
                        break
                    }
                    if (entry.heldSince !== undefined) {
                        await this.writeHeldSegments(entry, progress, retryBudget)
                        break
                    }
                    await this.writeSegments(entry, entry.personId, progress, retryBudget)
                    personhogStoreFlushCounter.inc({ outcome: 'success' })
                    break
                } catch (error) {
                    if (error instanceof NoRowsUpdatedError && redirects < REDIRECT_MAX_ATTEMPTS) {
                        // Merged or deleted since the fold; the lane is
                        // redirect-owned from here.
                        redirects += 1
                        entry.settleWrite?.()
                        entry.settleWrite = undefined
                        entry.directWriteSettled = undefined
                        viaRedirect = true
                        continue
                    }
                    if (error instanceof PersonhogPropertiesSizeError) {
                        // The rejected segment can never succeed, so it goes
                        // and the loop writes the remainder; the log covers
                        // the leader's per-team-throttled customer warning.
                        personhogStoreFlushCounter.inc({ outcome: 'size_violation' })
                        logger.warn('🤔', 'leader refused a write on properties size; the ops are discarded', {
                            team_id: entry.teamId,
                            person_id: entry.personId,
                            distinct_id: entry.distinctId,
                        })
                        entry.segments.shift()
                        progress.remaining -= 1
                        continue
                    }
                    if (error instanceof PersonhogPropertiesDepthError) {
                        // As above: the segment can never succeed.
                        personhogStoreFlushCounter.inc({ outcome: 'depth_violation' })
                        logger.warn('🤔', 'leader refused a write on properties nesting; the ops are discarded', {
                            team_id: entry.teamId,
                            person_id: entry.personId,
                            distinct_id: entry.distinctId,
                        })
                        entry.segments.shift()
                        progress.remaining -= 1
                        continue
                    }
                    if (error instanceof TransientBudgetSpentError) {
                        // Not this lane's failure; the pass counts the spent budget once.
                        throw error
                    }
                    if (error instanceof PersonhogFencedError) {
                        // Expected coordination, so it stays off the error
                        // series an alert would page on: the holder settles
                        // and a later round writes the lane.
                        personhogStoreFlushCounter.inc({ outcome: 'fenced' })
                        logger.warn('flush bounced on a lifecycle fence; the lane retries', {
                            teamId: entry.teamId,
                            personId: entry.personId,
                            fencingOpId: error.fencingOpId,
                        })
                    } else if (this.retriesTransportError(error, retryBudget)) {
                        personhogStoreFlushCounter.inc({ outcome: 'transient' })
                        logger.warn('transport failed a folded update; the flush retries the lane next round', {
                            teamId: entry.teamId,
                            personId: entry.personId,
                            error,
                        })
                    } else {
                        if (!(error instanceof CountedRedirectError)) {
                            personhogStoreFlushCounter.inc({ outcome: 'error' })
                            personhogStoreFlushErrorCounter.inc({ error: errorClassLabel(error) })
                        }
                        logger.error('Failed to flush folded update to personhog', {
                            teamId: entry.teamId,
                            personId: entry.personId,
                            error,
                        })
                    }
                    // The unwritten segments stay in the entry for the next pass.
                    throw error
                }
            }
        } finally {
            this.releaseWritten(personKey, entry)
        }
    }

    /**
     * Armed at claim time, not write start, so a merge cannot miss a lane
     * yet to reach its concurrency slot.
     */
    private claimForWrite(entry: OpsLaneEntry): void {
        entry.inFlight = true
        entry.settleWrite = undefined
        entry.directWriteSettled = new Promise((resolve) => {
            entry.settleWrite = resolve
        })
    }

    /**
     * Writes a lane's leading segments, removing each as it lands. The
     * answers are not cached: the projection already carries every folded
     * op, and the leader's refinement arrives on the next re-read.
     */
    private async writeSegments(
        entry: OpsLaneEntry,
        personId: string,
        progress: { remaining: number },
        retryBudget?: TransientRetryBudget
    ): Promise<void> {
        const count = Math.min(progress.remaining, entry.segments.length)
        for (let written = 0; written < count; written++) {
            // Checked per segment, so a deep lane that started inside the budget cannot outlive it.
            if (retryBudget !== undefined && this.transientBudgetExpired(retryBudget)) {
                throw new TransientBudgetSpentError('the flush transient retry budget ran out mid-lane')
            }
            const ops = entry.segments[0]
            const startedAt = Date.now()
            const { person: answer } = await this.repository
                .updatePersonProperties(
                    {
                        teamId: entry.teamId,
                        personId,
                        eventName: ops.eventName,
                        setProperties: ops.set,
                        setOnceProperties: ops.setOnce,
                        unsetProperties: ops.unset,
                        isIdentified: ops.isIdentified,
                        lastSeenAtMs: ops.lastSeenAtMs,
                        forceUpdate: ops.shouldForceUpdate,
                    },
                    CALLER_TAG
                )
                .catch((error: unknown) => {
                    if (retryBudget !== undefined && this.retriesTransportError(error, retryBudget)) {
                        retryBudget.expiresAt ??= startedAt + this.options.flushTransientRetryBudgetMs
                        retryBudget.transportRecovered = false
                    }
                    throw error
                })
            entry.segments.shift()
            progress.remaining -= 1
            // A null answer without a throw means the write applied and
            // the leader moved past what we held. Redirect writes are
            // excluded: the redirect purges the survivor itself.
            if (personId === entry.personId && answer === null) {
                this.clearPersonCacheForPersonId(`${entry.teamId}:${personId}`, 'stale_write_answer')
            }
        }
    }

    /**
     * Re-resolves a vanished person's distinct id and writes to whoever
     * owns it now, matching the Postgres merged-away recovery. One resolve
     * is enough: the saga repoints mappings before the leader answers a
     * tombstone, and no owner means a genuine delete. Returns whether the
     * ops were written; a delete drops them.
     */
    private async redirectToSurvivor(
        entry: OpsLaneEntry,
        progress: { remaining: number },
        retryBudget?: TransientRetryBudget
    ): Promise<boolean> {
        const distinctKey = `${entry.teamId}:${entry.distinctId}`
        const read = this.beginRead()
        let survivorId: string | undefined
        let purged: boolean
        try {
            const [resolved] = await this.resolveDistinctIds('redirect_survivor', [
                { teamId: entry.teamId, distinctId: entry.distinctId },
            ])
            survivorId = resolved?.person?.id
            purged = this.purgedSince(
                read,
                distinctKey,
                survivorId === undefined ? null : `${entry.teamId}:${survivorId}`
            )
        } finally {
            this.endRead(read)
        }
        if (survivorId === undefined || survivorId === entry.personId) {
            // Released, so later events re-resolve rather than folding onto
            // the corpse again.
            this.removeDistinctIdFromCache(entry.teamId, entry.distinctId, 'redirect_gone')
            this.clearPersonCacheForPersonId(`${entry.teamId}:${entry.personId}`, 'redirect_gone')
        }
        if (survivorId === undefined) {
            // The person was deleted after these ops folded. Postgres drops
            // them too; failing the flush would restart the processor and
            // replay every in-flight batch for ops no owner can take.
            personhogStoreFlushCounter.inc({ outcome: 'redirect_deleted' })
            logger.warn('🤔', 'ops dropped: the person was deleted and its distinct id resolves to nobody', {
                team_id: entry.teamId,
                person_id: entry.personId,
                distinct_id: entry.distinctId,
            })
            // Folds that arrived during the redirect stay for a later pass.
            entry.segments.splice(0, progress.remaining)
            progress.remaining = 0
            return false
        }
        if (survivorId === entry.personId) {
            personhogStoreFlushCounter.inc({ outcome: 'redirect_gone' })
            throw new CountedRedirectError(
                `person ${entry.personId} in team ${entry.teamId} vanished and ${entry.distinctId} resolves to ` +
                    `the same person; failing the flush to redeliver`
            )
        }
        // A key that no batch recorded gets no edge here, because nothing would ever release that edge.
        if (!purged && this.resolutions.has(distinctKey)) {
            this.setDistinctIdToPersonId(distinctKey, `${entry.teamId}:${survivorId}`)
        }
        this.clearPersonCacheForPersonId(`${entry.teamId}:${entry.personId}`, 'redirect_survivor')
        // Ops travel as they stand, deletions included, matching Postgres.
        try {
            await this.writeSegments(entry, survivorId, progress, retryBudget)
        } finally {
            // The survivor's projection cannot know about these ops, even
            // the partial set a failed write may have landed.
            this.clearPersonCacheForPersonId(`${entry.teamId}:${survivorId}`, 'redirect_survivor')
        }
        return true
    }

    /**
     * One identity call for every held lane due an answer, so a flush
     * costs one request however many ids wait for an owner. A lane whose
     * id has an owner becomes an ordinary lane for the write that follows;
     * one nobody owns waits inside its window and drops after it, counted.
     */
    private async resolveHeldLanes(): Promise<void> {
        const now = Date.now()
        const due = [...this.entries.entries()].filter(
            ([, entry]) =>
                entry.unresolved === true &&
                entry.segments.length > 0 &&
                !entry.inFlight &&
                (entry.lastResolvedAt === undefined ||
                    now - entry.lastResolvedAt >= HELD_RESOLVE_INTERVAL_MS ||
                    !this.heldLaneAlive(entry))
        )
        if (due.length === 0) {
            return
        }
        let answers: Awaited<ReturnType<PersonHogPersonWriteRepository['resolvePersonsByDistinctIds']>>
        try {
            answers = await this.resolveDistinctIds(
                'held_lanes',
                due.map(([, entry]) => ({ teamId: entry.teamId, distinctId: entry.distinctId }))
            )
        } catch (error) {
            // The held lanes stay unresolved and ask again at the next flush; the lanes with an owner still write.
            personhogStoreFlushCounter.inc({ outcome: 'held_resolve_failed' })
            logger.warn('held lanes could not be resolved; they wait for the next flush', {
                lanes: due.length,
                error: String(error),
            })
            return
        }
        const ownerByKey = new Map(answers.map((answer) => [`${answer.teamId}:${answer.distinctId}`, answer.person]))
        for (const [laneKey, entry] of due) {
            entry.lastResolvedAt = now
            const distinctKey = `${entry.teamId}:${entry.distinctId}`
            const owner = ownerByKey.get(distinctKey)
            if (owner == null) {
                if (this.heldLaneAlive(entry)) {
                    personhogStoreFlushCounter.inc({ outcome: 'held_deferred' })
                    continue
                }
                personhogStoreFlushCounter.inc({ outcome: 'held_unowned' })
                logger.warn('held ops dropped: the distinct id resolved to nobody for the whole hold window', {
                    team_id: entry.teamId,
                    distinct_id: entry.distinctId,
                })
                entry.segments.length = 0
                this.heldLaneOrder.delete(laneKey)
                if (!this.entryHeldByAnyBatch(laneKey)) {
                    this.entries.delete(laneKey)
                }
                continue
            }
            // A cached absence the resolve contradicts; the next read re-resolves.
            if (this.resolutions.get(distinctKey) === null) {
                this.resolutions.delete(distinctKey)
            }
            entry.personId = owner.id
            entry.unresolved = false
            this.heldLaneOrder.delete(laneKey)
        }
    }

    /**
     * The owner's projection cannot know a held lane's ops, so it is
     * dropped after the write either way; an owner merged away since the
     * resolve takes the redirect like any other lane.
     */
    private async writeHeldSegments(
        entry: OpsLaneEntry,
        progress: { remaining: number },
        retryBudget?: TransientRetryBudget
    ): Promise<void> {
        try {
            await this.writeSegments(entry, entry.personId, progress, retryBudget)
            personhogStoreFlushCounter.inc({ outcome: 'held_written' })
        } finally {
            this.clearPersonCacheForPersonId(`${entry.teamId}:${entry.personId}`, 'held_write')
        }
    }

    /** An entry still holding unwritten ops outlives its last reference. */
    releaseBatch(batchId: number): void {
        // Any prefetch still on the wire answers into nothing from here on.
        this.prefetchingBatches.delete(batchId)
        const keys = this.batchEntryKeys.get(batchId)
        this.batchEntryKeys.delete(batchId)
        for (const personKey of keys ?? []) {
            if (this.entryHeldByAnyBatch(personKey)) {
                continue
            }
            const entry = this.entries.get(personKey)
            if (entry && entry.segments.length > 0) {
                // The entry stays until its write drains it.
                continue
            }
            this.entries.delete(personKey)
        }
        this.releaseBatchId(batchId)
    }

    /**
     * The shadow valve: a shadow flush failure cannot fail the batch, so
     * unwritten segments only this batch was keeping are shed and counted
     * rather than growing without bound through an outage.
     */
    abandonBatch(batchId: number): void {
        this.prefetchingBatches.delete(batchId)
        const keys = this.batchEntryKeys.get(batchId)
        this.batchEntryKeys.delete(batchId)
        for (const personKey of keys ?? []) {
            if (this.entryHeldByAnyBatch(personKey)) {
                continue
            }
            const entry = this.entries.get(personKey)
            // A held lane waits out its window for an owner; the flush that
            // outlives the window drops it.
            if (entry && entry.segments.length > 0 && this.heldLaneAlive(entry)) {
                continue
            }
            if (entry?.inFlight) {
                // The flag hands the shed to the write's settle instead of
                // zeroing segments under it.
                entry.abandoned = true
                continue
            }
            if (entry && entry.segments.length > 0) {
                personhogStoreShadowShedCounter.inc(entry.segments.length)
                entry.segments.length = 0
            }
            this.entries.delete(personKey)
            this.heldLaneOrder.delete(personKey)
        }
        this.releaseBatchId(batchId)
    }

    /** Drops a batch's distinct-key references, freeing edges no other batch holds. */
    private releaseBatchId(batchId: number): void {
        const keys = this.batchDistinctKeys.get(batchId)
        this.batchDistinctKeys.delete(batchId)
        for (const distinctKey of keys ?? []) {
            const refs = (this.distinctKeyRefCount.get(distinctKey) ?? 1) - 1
            if (refs > 0) {
                this.distinctKeyRefCount.set(distinctKey, refs)
                continue
            }
            this.distinctKeyRefCount.delete(distinctKey)
            this.evictDistinctKey(distinctKey)
        }
    }

    /** Records that this batch is folding into a person's shared entry. */
    private referenceEntry(batchId: number, personKey: string): void {
        let keys = this.batchEntryKeys.get(batchId)
        if (!keys) {
            keys = new Set()
            this.batchEntryKeys.set(batchId, keys)
        }
        keys.add(personKey)
    }

    /** A scan, not a counter: batches number in the handful and a counter can drift. */
    private entryHeldByAnyBatch(personKey: string): boolean {
        for (const keys of this.batchEntryKeys.values()) {
            if (keys.has(personKey)) {
                return true
            }
        }
        return false
    }

    shutdown(): Promise<void> {
        // The data is redelivery-safe; the drain-order bug must be loud.
        const unwritten = [...this.entries.values()].filter((entry) => entry.segments.length > 0).length
        if (unwritten > 0) {
            return Promise.reject(
                new Error(`PersonhogPersonsStore shut down with ${unwritten} lanes holding unwritten ops`)
            )
        }
        return Promise.resolve()
    }
}
