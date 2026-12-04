import { Code, ConnectError } from '@connectrpc/connect'
import { isEqual } from 'lodash'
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
    PersonhogPersonNotFoundError,
    PersonhogPropertiesDepthError,
    PersonhogPropertiesSizeError,
} from '~/common/personhog/persons'
import { personResolveKeysPerCallHistogram } from '~/common/persons/metrics'
import { PersonClaimedByLifecycleOpError } from '~/common/persons/repositories/person-repository'
import { logger } from '~/common/utils/logger'
import { BatchWritingStore, BatchWritingStoreFlushStats } from '~/ingestion/common/stores/batch-writing-store'
import { Properties } from '~/plugin-scaffold'
import { InternalPerson, ValueMatcher } from '~/types'

import { isEmptyOps } from './person-intent'
import { PersonMergeCallFailedError, PersonMergeNotAppliedError } from './person-merge-types'
import { EventOps, foldOps, projectEventOps } from './person-update'
import { mergeOpIdFromRequest } from './person-uuid'

export const personhogStoreFlushCounter = new Counter({
    name: 'personhog_store_flush_ops_total',
    help: 'Lane write outcomes across the flush and merge-side paths, by outcome',
    labelNames: ['outcome'],
})

export const personhogStoreFlushErrorCounter = new Counter({
    name: 'personhog_store_flush_errors_total',
    help: 'Lane writes that failed without a classified outcome, by error class; the breakdown of flush_ops error',
    labelNames: ['error'],
})

export const personhogStoreMergeDrainCounter = new Counter({
    name: 'personhog_store_merge_drain_total',
    help: 'What the pre-merge drain did, by action',
    labelNames: ['action'],
})

export const personhogStorePrefetchFailedCounter = new Counter({
    name: 'personhog_store_prefetch_failed_total',
    help: 'Batch prefetches that failed, degrading the batch to resolving each distinct id on first touch',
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

export const personSessionElidedOpsCounter = new Counter({
    name: 'person_session_elided_ops_total',
    help: 'Event ops the session dropped because the person already satisfies them, by field; an event left with nothing writes nothing',
    labelNames: ['field'],
})

export type PersonhogBackend = Pick<
    PersonHogPersonWriteRepository,
    | 'resolvePersonsByDistinctIds'
    | 'fetchPersonById'
    | 'updatePersonProperties'
    | 'getOrCreatePersonByDistinctId'
    | 'mergePersons'
>

export interface PersonSessionOptions {
    maxConcurrentUpdates: number
    mergeMoveLimit: number
    requestTimeoutMs: number
    mergeTimeoutMs: number
    /**
     * How long a flush keeps writing a lane after a retriable transport error, counted from the first
     * such error. Zero fails the flush on the first one. Once a flush spends it, later flushes retry
     * nothing, because the consumer replays the batch elsewhere and an older write must not land after
     * the replay's newer one.
     */
    flushTransientRetryBudgetMs: number
    settleSamePersonMergesTeamAllowlist: string
    /**
     * Drops a $set to the value the person already holds, a $set_once of a key it has, and an $unset of
     * a key it lacks, judged against what this consumer last read plus its own unwritten ops. A
     * concurrent write from another consumer between that read and the flush can then win over an
     * event that would otherwise have written last.
     */
    elideUnchangedProperties: boolean
}

const DEFAULT_OPTIONS: PersonSessionOptions = {
    maxConcurrentUpdates: 10,
    mergeMoveLimit: 10_000,
    requestTimeoutMs: 3_000,
    mergeTimeoutMs: 35_000,
    flushTransientRetryBudgetMs: 10_000,
    settleSamePersonMergesTeamAllowlist: '',
    elideUnchangedProperties: false,
}

/** What the person gets on creation; a person found already there keeps its own. */
export interface PersonCreation {
    properties: Properties
    createdAtMs: number
    isIdentified: boolean
}

export interface MergePersonsSource {
    distinctId: string
    eventUuid: string
}

export interface MergePersonsRequest {
    teamId: number
    targetDistinctId: string
    /** Ordered; earlier sources beat later ones on property precedence, the target beats all. */
    sources: MergePersonsSource[]
    /** The source of the event that made this request; set only for a fold plan's request. */
    triggerSourceDistinctId?: string
    /** The merge event's ops; identity writes their $set and $set_once to the survivor. */
    eventOps: EventOps
    /** The idempotency root: the op id derives from it, so a redelivery cannot merge twice. */
    eventUuid: string
    allowIdentifiedSources: boolean
    /** Merge event created_at, epoch millis; consulted only where a person is born. */
    createdAtMs: number
}

/** The trigger id marks a fold request, so a single-pair fold counts as one too. */
export function isFoldRequest(request: MergePersonsRequest): boolean {
    return request.sources.length > 1 || request.triggerSourceDistinctId !== undefined
}

export type MergeFoldAbortReason = 'limit' | 'conflict' | 'refused' | 'error'

export interface MergePersonsResult extends MergeSagaResult {
    /** Multi-source only: the fold did not apply and the caller falls back to per-event merges. */
    foldAborted?: MergeFoldAbortReason
    /** Identity answered, so it wrote the event's $set, $set_once and identified flip; false when settled here. */
    identityAnswered: boolean
}

const CALLER_TAG = 'ingestion/personhog-store'

export const CREATE_EVENT_NAME = '$create_person'

/** Survivors one write follows through a merge chain before failing the flush to redelivery. */
const REDIRECT_MAX_HOPS = 3

/** Destroyed persons remembered; forgetting one costs a wasted write and a re-resolve, never a wrong answer. */
const TOMBSTONE_LIMIT = 100_000

// Past the limit the earliest op id is forgotten, and a retry of that op can then settle locally and leave an
// open saga to the lifecycle sweeper.
const NO_VERDICT_MERGE_OPS_LIMIT = 10_000

const WAIT_FIRST_MS = 250
const WAIT_MAX_MS = 2_000

const FLUSH_RETRY_CODES = new Set([Code.Unavailable, Code.DeadlineExceeded, Code.Canceled, Code.Aborted])

function isTransientTransportError(error: unknown): boolean {
    return (
        error instanceof ConnectError &&
        (error as { isRetriable?: boolean }).isRetriable === true &&
        FLUSH_RETRY_CODES.has(error.code)
    )
}

function jitteredWait(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms * (0.5 + Math.random() * 0.5)))
}

/** Shallow: callers may replace fields, never edit properties in place. */
function snapshot(person: InternalPerson): InternalPerson {
    return { ...person }
}

function identityDocument(identity: PersonIdentity): InternalPerson {
    return { ...identity, properties: {} }
}

interface Entry {
    key: string
    teamId: number
    personId: string
    identity: PersonIdentity
    /** The leader's document as last read or written, or the answer of a creation or merge; null until read. */
    base: InternalPerson | null
    /** The base with every unwritten segment applied: what events see. Null while the base is. */
    view: InternalPerson | null
    /** Unwritten ops, oldest first. A new segment starts only where foldOps cannot compose. */
    lane: EventOps[]
    /** The segment on the wire, out of the lane so that folds arriving meanwhile cannot change it. */
    writing: EventOps | null
    /** Every write of this person queues here, so flushes and merge drains write it one at a time. */
    chain: Promise<void>
    queued: number
    loading: Promise<void> | null
    /** A distinct id resolving here, for finding the survivor once the leader no longer knows the person. */
    distinctId: string
    /**
     * The survivor's person id once this person merged away: the lane's ops are written there, in order, from
     * this entry, so they stay owed by every flush that owed this person.
     */
    redirectTo: string | null
    lastBatch: number
}

interface Edge {
    /** Null records that the distinct id has no person. */
    personKey: string | null
    lastBatch: number
}

interface FlushBudget {
    disabled: boolean
    expiresAt?: number
}

/** Null for a merge drain, which never waits out a transport failure. */
type WriteBudget = FlushBudget | null

type Lookup = { state: 'unknown' } | { state: 'absent' } | { state: 'present'; entry: Entry }

/**
 * The persons of the events this consumer processes, kept between identity and the leader.
 *
 * Identity owns which person a distinct id belongs to, and the leader owns the person's document.
 * The session keeps what events need meanwhile: an edge per distinct id, and per person the last
 * document it saw plus the ops it has not written yet. Writes queue on one chain per person, so a
 * flush and a merge drain never write the same person at once.
 *
 * Cached state only ever moves forward. A person a merge destroyed is tombstoned with its survivor,
 * so a late answer naming it lands on the survivor instead. A document installs only above the
 * version already held. An absence never replaces a present edge. Anything stale that still slips
 * through is corrected when the leader refuses the write: the person's remaining ops are written to
 * whoever its distinct id belongs to now. Ops never move between persons, so a flush that owed a
 * person's ops writes them wherever they go.
 */
export class PersonSession implements BatchWritingStore<void> {
    private options: PersonSessionOptions
    private edges = new Map<string, Edge>()
    private entries = new Map<string, Entry>()
    /** Destroyed person key to its survivor's key, or null for a delete; insertion-ordered for trimming. */
    private tombstones = new Map<string, string | null>()
    private pendingPrefetches = new Map<string, Promise<void>>()
    private openBatches = new Set<number>()
    /**
     * Op ids of merge calls with no verdict. Such a call can have its saga past the step that repoints
     * the mappings while the op is still open, and only a call under the same op id resumes it, so a
     * merge under a remembered op id goes to identity even when its ids already share a person.
     */
    private noVerdictMergeOps = new Set<string>()
    private settlesSamePersonMerges: ValueMatcher<number>
    private transientBudgetSpent = false
    private fenceWaitBudgetMs: number

    constructor(
        private backend: PersonhogBackend,
        options?: Partial<PersonSessionOptions>
    ) {
        this.options = { ...DEFAULT_OPTIONS, ...options }
        this.settlesSamePersonMerges = buildIntegerMatcher(this.options.settleSamePersonMergesTeamAllowlist, true)
        const integer = (name: string, value: number, min: number): void => {
            if (!Number.isInteger(value) || value < min) {
                throw new Error(`${name} must be an integer >= ${min}, got ${value}`)
            }
        }
        integer('PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT', this.options.mergeMoveLimit, 1)
        integer('PERSONHOG_STORE_MAX_CONCURRENT_UPDATES', this.options.maxConcurrentUpdates, 1)
        integer('PERSONHOG_TIMEOUT_MS', this.options.requestTimeoutMs, 1)
        integer('PERSONHOG_MERGE_TIMEOUT_MS', this.options.mergeTimeoutMs, 1)
        integer('PERSONHOG_STORE_FLUSH_TRANSIENT_RETRY_BUDGET_MS', this.options.flushTransientRetryBudgetMs, 0)
        // A merge saga holds its source's fence until it completes, so a fenced lane waits as long as a merge
        // caller does, and at least one write's full transport retry budget.
        this.fenceWaitBudgetMs = Math.max(
            (TRANSPORT_MAX_RETRIES + 1) * this.options.requestTimeoutMs + TRANSPORT_MAX_BACKOFF_MS,
            this.options.mergeTimeoutMs
        )
    }

    /** The batch's view of the session; registers the batch until `releaseBatch`. */
    forBatch(batchId: number): PersonBatch {
        this.openBatches.add(batchId)
        return new PersonBatch(this, batchId)
    }

    /** Existence for personless events: identity's answer, never a leader read. */
    async observe(teamId: number, distinctId: string, batchId: number): Promise<InternalPerson | null> {
        let found = await this.resolveDistinctId(teamId, distinctId, batchId)
        if (found.state === 'unknown') {
            // Identity named a person this session saw destroyed; a fresh answer names its survivor.
            found = await this.resolveDistinctId(teamId, distinctId, batchId)
        }
        if (found.state !== 'present') {
            return null
        }
        const { entry } = found
        return snapshot(entry.view ?? identityDocument(entry.identity))
    }

    async apply(
        teamId: number,
        distinctId: string,
        ops: EventOps,
        creation: PersonCreation,
        batchId: number
    ): Promise<InternalPerson> {
        for (let attempt = 0; attempt < REDIRECT_MAX_HOPS; attempt++) {
            let entry = await this.documentFor(teamId, distinctId, batchId)
            if (entry === null) {
                const outcome = await this.backend.getOrCreatePersonByDistinctId(
                    {
                        teamId,
                        distinctId,
                        eventName: CREATE_EVENT_NAME,
                        setProperties: creation.properties,
                        createdAtMs: creation.createdAtMs,
                        isIdentified: creation.isIdentified,
                    },
                    CALLER_TAG
                )
                if (outcome.created) {
                    // Creation wrote the event's properties; nothing is left to fold.
                    return snapshot(this.installCreated(teamId, distinctId, outcome.person, batchId).view!)
                }
                this.installResolved(teamId, distinctId, outcome.person, batchId, true)
                entry = await this.documentFor(teamId, distinctId, batchId)
            }
            // A merge settled while the read waited can have destroyed this person; the edge knows where to.
            if (entry !== null && this.entries.get(entry.key) === entry && !this.tombstones.has(entry.key)) {
                return this.fold(entry, ops)
            }
        }
        throw Object.assign(new Error(`the person of a distinct id in team ${teamId} kept moving while it was read`), {
            isRetriable: true,
        })
    }

    /**
     * Resolves and reads the batch's distinct ids in one identity call and one leader read per person
     * that needs its document. Fired without waiting; reads of a covered id wait for it. Never rejects.
     */
    prefetch(keys: { teamId: number; distinctId: string; needsDocument: boolean }[], batchId: number): void {
        const unresolved = new Map<string, { teamId: number; distinctId: string; needsDocument: boolean }>()
        const documents = new Set<Entry>()
        for (const key of keys) {
            const distinctKey = `${key.teamId}:${key.distinctId}`
            const found = this.lookup(key.teamId, key.distinctId)
            if (found.state === 'present') {
                this.touch(found.entry, distinctKey, batchId)
                if (key.needsDocument && found.entry.base === null) {
                    documents.add(found.entry)
                }
            } else if (found.state === 'unknown' && !this.pendingPrefetches.has(distinctKey)) {
                const pending = unresolved.get(distinctKey)
                unresolved.set(distinctKey, { ...key, needsDocument: key.needsDocument || !!pending?.needsDocument })
            }
        }
        if (unresolved.size === 0 && documents.size === 0) {
            return
        }
        const run = this.runPrefetch([...unresolved.values()], documents, batchId)
        for (const distinctKey of unresolved.keys()) {
            this.pendingPrefetches.set(distinctKey, run)
        }
        void run.finally(() => {
            for (const distinctKey of unresolved.keys()) {
                if (this.pendingPrefetches.get(distinctKey) === run) {
                    this.pendingPrefetches.delete(distinctKey)
                }
            }
        })
    }

    private async runPrefetch(
        unresolved: { teamId: number; distinctId: string; needsDocument: boolean }[],
        documents: Set<Entry>,
        batchId: number
    ): Promise<void> {
        try {
            if (unresolved.length > 0) {
                const answers = await this.resolve('prefetch', unresolved)
                answers.forEach((answer, i) => {
                    // A prefetch answer only fills holes: anything the batch learned since it went out is newer.
                    const entry = this.installResolved(answer.teamId, answer.distinctId, answer.person, batchId, false)
                    if (entry !== null && unresolved[i].needsDocument && entry.base === null) {
                        documents.add(entry)
                    }
                })
            }
            const limit = pLimit(this.options.maxConcurrentUpdates)
            await Promise.all([...documents].map((entry) => limit(() => this.load(entry))))
        } catch (error) {
            personhogStorePrefetchFailedCounter.inc()
            logger.warn('personhog prefetch failed; resolution falls back to first touch', { error })
        }
    }

    private async documentFor(teamId: number, distinctId: string, batchId: number): Promise<Entry | null> {
        for (let attempt = 0; attempt < 2; attempt++) {
            const found = await this.resolveDistinctId(teamId, distinctId, batchId)
            if (found.state === 'absent') {
                return null
            }
            if (found.state === 'unknown') {
                // Identity named a person this session saw destroyed; ask again.
                continue
            }
            const { entry } = found
            if (entry.base === null) {
                await this.load(entry)
            }
            if (entry.base !== null) {
                return entry
            }
        }
        throw Object.assign(
            new Error(`identity and the leader disagree on the person of a distinct id in team ${teamId}`),
            { isRetriable: true }
        )
    }

    private async resolveDistinctId(teamId: number, distinctId: string, batchId: number): Promise<Lookup> {
        const distinctKey = `${teamId}:${distinctId}`
        let found = this.lookup(teamId, distinctId)
        if (found.state === 'unknown') {
            const pending = this.pendingPrefetches.get(distinctKey)
            if (pending) {
                await pending
                found = this.lookup(teamId, distinctId)
            }
        }
        if (found.state === 'unknown') {
            const [answer] = await this.resolve('fetch_for_update', [{ teamId, distinctId }])
            this.installResolved(teamId, distinctId, answer?.person ?? null, batchId, true)
            found = this.lookup(teamId, distinctId)
        }
        if (found.state === 'present') {
            this.touch(found.entry, distinctKey, batchId)
        } else if (found.state === 'absent') {
            this.touchEdge(distinctKey, batchId)
        }
        return found
    }

    /**
     * One leader read per entry at a time. A gone person is tombstoned so its edges re-resolve, unless a
     * merge verdict already named its survivor.
     */
    private load(entry: Entry): Promise<void> {
        entry.loading ??= this.backend
            .fetchPersonById(entry.teamId, entry.personId, CALLER_TAG)
            .then((document) => {
                if (document === null) {
                    if (!this.tombstones.has(entry.key)) {
                        this.tombstone(entry.key, null)
                    }
                    return
                }
                this.installDocument(entry, document, true)
            })
            .finally(() => {
                entry.loading = null
            })
        return entry.loading
    }

    private resolve(
        site: 'prefetch' | 'fetch_for_update' | 'merge_participants' | 'redirect_survivor',
        keys: DistinctIdKey[]
    ): ReturnType<PersonhogBackend['resolvePersonsByDistinctIds']> {
        personResolveKeysPerCallHistogram.observe({ backend: 'personhog', site }, keys.length)
        return this.backend.resolvePersonsByDistinctIds(
            keys.map(({ teamId, distinctId }) => ({ teamId, distinctId })),
            CALLER_TAG
        )
    }

    private lookup(teamId: number, distinctId: string): Lookup {
        const distinctKey = `${teamId}:${distinctId}`
        const edge = this.edges.get(distinctKey)
        if (edge === undefined) {
            return { state: 'unknown' }
        }
        if (edge.personKey === null) {
            return { state: 'absent' }
        }
        const personKey = this.follow(edge.personKey)
        const entry = personKey === null ? undefined : this.entries.get(personKey)
        if (entry === undefined) {
            this.edges.delete(distinctKey)
            return { state: 'unknown' }
        }
        edge.personKey = entry.key
        return { state: 'present', entry }
    }

    /** The live person a key stands for, following merges; null for a deleted or unknown fate. */
    private follow(personKey: string): string | null {
        let key: string | null = personKey
        for (let hops = 0; key !== null && this.tombstones.has(key); hops++) {
            if (hops > REDIRECT_MAX_HOPS * 4) {
                return null
            }
            key = this.tombstones.get(key)!
        }
        return key
    }

    private tombstone(personKey: string, survivorKey: string | null): void {
        this.tombstones.delete(personKey)
        this.tombstones.set(personKey, survivorKey)
        if (this.tombstones.size > TOMBSTONE_LIMIT) {
            const [oldest] = this.tombstones.keys()
            this.tombstones.delete(oldest)
        }
        const entry = this.entries.get(personKey)
        if (entry !== undefined && entry.lane.length === 0 && entry.writing === null && entry.queued === 0) {
            this.entries.delete(personKey)
        }
    }

    private touch(entry: Entry, distinctKey: string, batchId: number): void {
        entry.lastBatch = Math.max(entry.lastBatch, batchId)
        this.touchEdge(distinctKey, batchId)
    }

    private touchEdge(distinctKey: string, batchId: number): void {
        const edge = this.edges.get(distinctKey)
        if (edge !== undefined) {
            edge.lastBatch = Math.max(edge.lastBatch, batchId)
        }
    }

    private entryFor(teamId: number, identity: PersonIdentity, distinctId: string, batchId: number): Entry {
        const key = `${teamId}:${identity.id}`
        let entry = this.entries.get(key)
        if (entry === undefined) {
            entry = {
                key,
                teamId,
                personId: identity.id,
                identity,
                base: null,
                view: null,
                lane: [],
                writing: null,
                chain: Promise.resolve(),
                queued: 0,
                loading: null,
                distinctId,
                redirectTo: null,
                lastBatch: batchId,
            }
            this.entries.set(key, entry)
        }
        entry.lastBatch = Math.max(entry.lastBatch, batchId)
        return entry
    }

    /**
     * Records identity's answer for a distinct id and returns the entry it names. A destroyed person
     * lands on its survivor. An absence never replaces a present edge, and with `overwrite` false a
     * present edge stays as it is.
     */
    private installResolved(
        teamId: number,
        distinctId: string,
        identity: PersonIdentity | null,
        batchId: number,
        overwrite: boolean
    ): Entry | null {
        const distinctKey = `${teamId}:${distinctId}`
        const standing = this.lookup(teamId, distinctId)
        if (identity === null) {
            if (standing.state !== 'present') {
                this.edges.set(distinctKey, { personKey: null, lastBatch: batchId })
            }
            return null
        }
        if (standing.state === 'present' && !overwrite) {
            return standing.entry
        }
        const personKey = `${teamId}:${identity.id}`
        const liveKey = this.follow(personKey)
        if (liveKey === null) {
            return null
        }
        const entry =
            liveKey === personKey
                ? this.entryFor(teamId, identity, distinctId, batchId)
                : (this.entries.get(liveKey) ?? null)
        if (entry === null) {
            return null
        }
        this.edges.set(distinctKey, { personKey: entry.key, lastBatch: batchId })
        return entry
    }

    private installCreated(teamId: number, distinctId: string, person: InternalPerson, batchId: number): Entry {
        const entry = this.entryFor(teamId, person, distinctId, batchId)
        this.installDocument(entry, person, true)
        this.edges.set(`${teamId}:${distinctId}`, { personKey: entry.key, lastBatch: batchId })
        return entry
    }

    /**
     * Installs a document strictly newer than the held one and re-applies the unwritten ops on top.
     * A read can race the write on the wire, so it re-applies that segment too; a write's own answer
     * already carries it.
     */
    private installDocument(entry: Entry, document: InternalPerson, includeWriting: boolean): void {
        if (entry.base !== null && document.version <= entry.base.version) {
            return
        }
        entry.base = snapshot(document)
        const { properties: _properties, ...identity } = document
        entry.identity = identity
        this.reproject(entry, includeWriting)
    }

    private reproject(entry: Entry, includeWriting: boolean): void {
        if (entry.base === null) {
            return
        }
        const unwritten = includeWriting && entry.writing !== null ? [entry.writing, ...entry.lane] : entry.lane
        entry.view = unwritten.reduce((person, ops) => projectEventOps(ops, person), entry.base)
    }

    private fold(entry: Entry, ops: EventOps): InternalPerson {
        const view = entry.view!
        const owed = this.elide(ops, entry.base!, view)
        if (isEmptyOps(owed)) {
            return snapshot(view)
        }
        const last = entry.lane.length - 1
        const folded = last < 0 ? null : foldOps(entry.lane[last], owed)
        if (folded === null) {
            entry.lane.push(owed)
        } else {
            entry.lane[last] = folded
        }
        entry.view = projectEventOps(owed, view)
        return snapshot(entry.view)
    }

    /**
     * Drops what the person already satisfies. Identity and last-seen only move forward, so a document
     * the leader wrote that has them keeps them; they are judged against that document, not against
     * unwritten ops that a refused write could still discard.
     */
    private elide(ops: EventOps, base: InternalPerson, view: InternalPerson): EventOps {
        let owed = ops
        if (owed.isIdentified && base.is_identified) {
            personSessionElidedOpsCounter.inc({ field: 'is_identified' })
            owed = { ...owed, isIdentified: undefined }
        }
        if (
            owed.lastSeenAtMs !== undefined &&
            base.last_seen_at !== null &&
            base.last_seen_at.toMillis() >= owed.lastSeenAtMs
        ) {
            personSessionElidedOpsCounter.inc({ field: 'last_seen_at' })
            owed = { ...owed, lastSeenAtMs: undefined }
        }
        if (this.options.elideUnchangedProperties && !owed.denied) {
            owed = this.elideUnchangedProperties(owed, view.properties)
        }
        return owed
    }

    /** A key both set and unset by one event resolves against the stored value, so it is never elided. */
    private elideUnchangedProperties(ops: EventOps, properties: Properties): EventOps {
        const unset = new Set(ops.unset)
        const set: Properties = {}
        for (const [key, value] of Object.entries(ops.set)) {
            if (unset.has(key) || !(key in properties) || !isEqual(properties[key], value)) {
                set[key] = value
            }
        }
        const setOnce: Properties = {}
        for (const [key, value] of Object.entries(ops.setOnce)) {
            if (unset.has(key) || properties[key] === undefined) {
                setOnce[key] = value
            }
        }
        const kept = ops.unset.filter((key) => key in ops.set || key in ops.setOnce || key in properties)
        const elided =
            Object.keys(ops.set).length -
            Object.keys(set).length +
            Object.keys(ops.setOnce).length -
            Object.keys(setOnce).length +
            ops.unset.length -
            kept.length
        if (elided === 0) {
            return ops
        }
        personSessionElidedOpsCounter.inc({ field: 'properties' }, elided)
        return { ...ops, set, setOnce, unset: kept }
    }

    /** Queues a write of everything the lane holds when the write starts. */
    private enqueueWrite(entry: Entry, budget: WriteBudget): Promise<void> {
        entry.queued += 1
        const run = entry.chain.then(() => this.writeLane(entry, budget))
        const settled = (): void => {
            entry.queued -= 1
        }
        entry.chain = run.then(settled, settled)
        return run
    }

    private async writeLane(entry: Entry, budget: WriteBudget): Promise<void> {
        const owed = entry.lane.length
        for (let written = 0; written < owed && entry.lane.length > 0; written++) {
            const ops = entry.lane.shift()!
            entry.writing = ops
            try {
                await this.writeSegment(entry, ops, budget)
            } catch (error) {
                entry.lane.unshift(ops)
                throw error
            } finally {
                entry.writing = null
            }
        }
    }

    /**
     * Writes one segment to the person, or to its survivor once it merged away. A fence is not waited out
     * here: the write leaves the chain, so that a merge drain queued behind it can resume its own saga, and
     * the flush retries the person between rounds.
     */
    private async writeSegment(entry: Entry, ops: EventOps, budget: WriteBudget): Promise<void> {
        let waitMs = WAIT_FIRST_MS
        let hops = 0
        for (;;) {
            const startedAt = Date.now()
            const personId = entry.redirectTo ?? entry.personId
            try {
                const { person } = await this.backend.updatePersonProperties(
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
                personhogStoreFlushCounter.inc({ outcome: entry.redirectTo === null ? 'success' : 'redirected' })
                const target = this.entries.get(`${entry.teamId}:${personId}`)
                if (person !== null && target !== undefined) {
                    // The answer carries this segment, but not a write the survivor has in flight.
                    this.installDocument(target, person, target !== entry)
                }
                return
            } catch (error) {
                if (error instanceof PersonhogPersonNotFoundError) {
                    hops += 1
                    if (hops > REDIRECT_MAX_HOPS) {
                        personhogStoreFlushCounter.inc({ outcome: 'redirect_gone' })
                        throw new Error(
                            `person ${entry.personId} in team ${entry.teamId} kept merging away; failing to redeliver`
                        )
                    }
                    const survivorId = await this.survivorOf(entry, personId)
                    if (survivorId === null) {
                        // Deleted: no person owns these ops, and failing would replay every batch in flight for them.
                        personhogStoreFlushCounter.inc({ outcome: 'redirect_deleted' })
                        logger.warn(
                            '🤔',
                            'ops dropped: the person was deleted and its distinct id resolves to nobody',
                            {
                                team_id: entry.teamId,
                                person_id: personId,
                            }
                        )
                        entry.lane.splice(0)
                        return
                    }
                    entry.redirectTo = survivorId
                    continue
                }
                if (error instanceof PersonhogPropertiesSizeError || error instanceof PersonhogPropertiesDepthError) {
                    // No retry can succeed, so the segment goes; the leader warns the customer.
                    const outcome = error instanceof PersonhogPropertiesSizeError ? 'size_violation' : 'depth_violation'
                    personhogStoreFlushCounter.inc({ outcome })
                    logger.warn('🤔', 'leader refused a write on its properties limits; the ops are discarded', {
                        team_id: entry.teamId,
                        person_id: personId,
                        outcome,
                    })
                    this.reproject(entry, false)
                    return
                }
                if (error instanceof PersonhogFencedError) {
                    personhogStoreFlushCounter.inc({ outcome: 'fenced' })
                    throw error
                }
                if (
                    budget !== null &&
                    !budget.disabled &&
                    !this.transientBudgetSpent &&
                    this.options.flushTransientRetryBudgetMs > 0 &&
                    isTransientTransportError(error)
                ) {
                    personhogStoreFlushCounter.inc({ outcome: 'transient' })
                    budget.expiresAt ??= startedAt + this.options.flushTransientRetryBudgetMs
                    if (Date.now() >= budget.expiresAt) {
                        personhogStoreFlushCounter.inc({ outcome: 'transient_exhausted' })
                        this.transientBudgetSpent = true
                        throw error
                    }
                    await jitteredWait(waitMs)
                    waitMs = Math.min(waitMs * 2, WAIT_MAX_MS)
                    continue
                }
                personhogStoreFlushCounter.inc({ outcome: 'error' })
                personhogStoreFlushErrorCounter.inc({ error: errorClassLabel(error) })
                logger.error('Failed to write person ops to personhog', {
                    teamId: entry.teamId,
                    personId,
                    error,
                })
                throw error
            }
        }
    }

    private async survivorOf(entry: Entry, personId: string): Promise<string | null> {
        const goneKey = `${entry.teamId}:${personId}`
        const known = this.tombstones.get(goneKey)
        if (typeof known === 'string') {
            const survivorKey = this.follow(goneKey)
            if (survivorKey !== null) {
                return survivorKey.slice(survivorKey.indexOf(':') + 1)
            }
        }
        const [answer] = await this.resolve('redirect_survivor', [
            { teamId: entry.teamId, distinctId: entry.distinctId },
        ])
        const identity = answer?.person ?? null
        if (identity === null) {
            this.tombstone(goneKey, null)
            return null
        }
        if (identity.id === personId) {
            personhogStoreFlushCounter.inc({ outcome: 'redirect_gone' })
            throw new Error(
                `person ${personId} in team ${entry.teamId} vanished and its distinct id still resolves to it; failing to redeliver`
            )
        }
        this.tombstone(goneKey, `${entry.teamId}:${identity.id}`)
        return identity.id
    }

    /**
     * Writes every person holding ops or a write in flight. Ops folded after the flush starts belong to
     * batches that flush later. A person a lifecycle op fences is retried in rounds until the fence clears
     * or the wait runs out. Fails when any person cannot be written, leaving its ops for the next flush.
     */
    async flush(): Promise<void> {
        const budget: FlushBudget = { disabled: this.transientBudgetSpent }
        const limit = pLimit(this.options.maxConcurrentUpdates)
        let owed = [...this.entries.values()].filter(
            (entry) => entry.lane.length > 0 || entry.writing !== null || entry.queued > 0
        )
        let fenceDeadline: number | undefined
        let waitMs = WAIT_FIRST_MS
        while (owed.length > 0) {
            const results = await Promise.allSettled(owed.map((entry) => limit(() => this.enqueueWrite(entry, budget))))
            const fenced: Entry[] = []
            let failure: { reason: unknown } | undefined
            results.forEach((result, i) => {
                if (result.status === 'rejected') {
                    if (result.reason instanceof PersonhogFencedError) {
                        fenced.push(owed[i])
                    } else {
                        failure ??= { reason: result.reason }
                    }
                }
            })
            if (failure !== undefined) {
                throw failure.reason
            }
            if (fenced.length > 0) {
                fenceDeadline ??= Date.now() + this.fenceWaitBudgetMs
                if (Date.now() >= fenceDeadline) {
                    personhogStoreFlushCounter.inc({ outcome: 'fence_exhausted' })
                    throw new Error(
                        `flush cannot complete: ${fenced.length} persons still fenced by a lifecycle op after ${this.fenceWaitBudgetMs}ms`
                    )
                }
                await jitteredWait(waitMs)
                waitMs = Math.min(waitMs * 2, WAIT_MAX_MS)
            }
            owed = fenced
        }
    }

    /**
     * Runs identity's merge and installs what its verdict proves: the named ids map to the survivor, and
     * merged sources are tombstoned with it, their remaining ops written there. Buffered ops of the persons
     * involved are written first, so they fold with the merge's precedence. Without a full verdict, every
     * id of the persons involved re-resolves.
     */
    async mergePersons(request: MergePersonsRequest, batchId: number): Promise<MergePersonsResult> {
        const { teamId } = request
        const moveLimit = this.options.mergeMoveLimit
        const sourceIds = request.sources.map((source) => source.distinctId)
        const opId = mergeOpIdFromRequest(teamId, request.eventUuid, request.targetDistinctId, sourceIds, moveLimit)
        const namedIds = [request.targetDistinctId, ...sourceIds]

        // The persons this session believes the named ids belong to: a stale edge can name a person the
        // fresh resolve no longer sees, and its ops still need writing first.
        const affected = new Set<string>()
        for (const distinctId of namedIds) {
            const found = this.lookup(teamId, distinctId)
            if (found.state === 'present') {
                affected.add(found.entry.key)
            }
        }
        const settles = this.settlesSamePersonMerges(teamId)
        const drains = this.teamHasUnwrittenOps(teamId)
        if (settles || drains) {
            const participants = await this.resolveMergeParticipants(teamId, namedIds)
            for (const personId of participants.values()) {
                if (personId !== null) {
                    affected.add(this.follow(`${teamId}:${personId}`) ?? `${teamId}:${personId}`)
                }
            }
            if (settles) {
                const settled = this.settleSamePersonMerge(request, opId, participants, batchId)
                if (settled !== null) {
                    return settled
                }
            }
            if (drains) {
                await this.drainBeforeMerge(teamId, affected, opId)
            }
        } else {
            personhogStoreMergeDrainCounter.inc({ action: 'skipped_no_unwritten_ops' })
        }

        this.rememberNoVerdictMerge(opId)
        let result: MergeSagaResult
        try {
            result = await this.backend.mergePersons(
                {
                    teamId,
                    targetDistinctId: request.targetDistinctId,
                    sources: request.sources,
                    eventSet: request.eventOps.set,
                    eventSetOnce: request.eventOps.setOnce,
                    opId,
                    allowIdentifiedSources: request.allowIdentifiedSources,
                    moveLimit,
                    // The saga refuses a negative created_at and pre-1970 events exist.
                    createdAtMs: Math.max(0, request.createdAtMs),
                    creatorEventUuid: request.eventUuid,
                },
                CALLER_TAG
            )
        } catch (error) {
            // The saga may have merged the persons without answering.
            this.forgetPersons(teamId, namedIds, affected)
            throw this.mergeCallError(error)
        }
        this.noVerdictMergeOps.delete(opId)
        for (const source of result.results) {
            personhogStoreMergeOutcomeCounter.inc({ outcome: source.outcome })
        }
        // A failed or unnamed verdict does not say which persons survived.
        if (result.results.some((source) => source.outcome === 'error' || source.outcome === 'unknown')) {
            this.forgetPersons(teamId, namedIds, affected)
        }
        this.installVerdict(request, result, batchId)

        if (isFoldRequest(request)) {
            const aborted = foldAbortReason(result)
            if (aborted !== null) {
                return { survivor: null, results: [], foldAborted: aborted, identityAnswered: true }
            }
        }
        const survivorKey = result.survivor ? `${teamId}:${result.survivor.id}` : null
        const survivor = survivorKey === null ? undefined : this.entries.get(survivorKey)
        if (survivor !== undefined && survivor.base === null) {
            // The event's ops land on the survivor next, which reads it anyway; reading it here also hands the
            // caller its properties. A failed read leaves that to the next touch.
            await this.load(survivor).catch((error: unknown) => {
                logger.warn('survivor read failed for a merge', {
                    team_id: teamId,
                    person_id: survivor.personId,
                    error: String(error),
                })
            })
        }
        return {
            survivor: survivor?.view ? snapshot(survivor.view) : result.survivor,
            results: result.results,
            identityAnswered: true,
        }
    }

    private installVerdict(request: MergePersonsRequest, result: MergeSagaResult, batchId: number): void {
        const { teamId } = request
        if (result.survivor === null) {
            for (const distinctId of [request.targetDistinctId, ...request.sources.map((s) => s.distinctId)]) {
                this.edges.delete(`${teamId}:${distinctId}`)
            }
            return
        }
        const survivor = this.entryFor(teamId, result.survivor, request.targetDistinctId, batchId)
        for (const source of result.results) {
            if (
                source.outcome === 'merged' &&
                source.sourcePersonId !== null &&
                source.sourcePersonId !== survivor.personId
            ) {
                const sourceKey = `${teamId}:${source.sourcePersonId}`
                // Ops folded onto the source while the merge ran stay in its lane, in order, and go to the survivor.
                const sourceEntry = this.entries.get(sourceKey)
                if (sourceEntry !== undefined) {
                    sourceEntry.redirectTo = survivor.personId
                }
                this.tombstone(sourceKey, survivor.key)
            }
            if (['merged', 'attached', 'noop_same_person'].includes(source.outcome)) {
                this.edges.set(`${teamId}:${source.sourceDistinctId}`, { personKey: survivor.key, lastBatch: batchId })
            }
        }
        this.edges.set(`${teamId}:${request.targetDistinctId}`, { personKey: survivor.key, lastBatch: batchId })
        if ('properties' in result.survivor) {
            this.installDocument(survivor, result.survivor, true)
        }
    }

    private forgetPersons(teamId: number, distinctIds: string[], personKeys: Set<string>): void {
        for (const distinctId of distinctIds) {
            this.edges.delete(`${teamId}:${distinctId}`)
        }
        if (personKeys.size === 0) {
            return
        }
        for (const [distinctKey, edge] of this.edges) {
            if (edge.personKey !== null && personKeys.has(edge.personKey)) {
                this.edges.delete(distinctKey)
            }
        }
    }

    private mergeCallError(error: unknown): Error {
        // A validation refusal is a verdict redelivery meets forever, so it propagates raw.
        if (error instanceof ConnectError && error.code === Code.InvalidArgument) {
            personhogStoreMergeCallFailedCounter.inc({ error: 'InvalidArgumentSettled' })
            return error
        }
        if (
            error instanceof ConnectError &&
            error.metadata.get(SEMANTIC_REFUSAL_METADATA_KEY) === SEMANTIC_REFUSAL_OP_ID_REUSED
        ) {
            personhogStoreMergeCallFailedCounter.inc({ error: 'OpIdReusedSettled' })
            return error
        }
        const notApplied = error instanceof ConnectError ? error.metadata.get(NOT_APPLIED_METADATA_KEY) : null
        if (notApplied !== null && error instanceof ConnectError) {
            const reason = /^[a-z0-9_-]{1,64}$/i.test(notApplied) ? notApplied : 'unknown'
            personhogStoreMergeCallFailedCounter.inc({ error: `not_applied_${reason}` })
            return new PersonMergeNotAppliedError(
                `personhog merge refused before it ran (${reason}): ${error.message}`,
                reason,
                error
            )
        }
        personhogStoreMergeCallFailedCounter.inc({
            error:
                error instanceof ConnectError
                    ? `connect_${Code[error.code] ?? error.code}`
                    : error instanceof Error
                      ? error.constructor.name
                      : 'unknown',
        })
        return new PersonMergeCallFailedError(
            `personhog merge call failed with no verdict: ${error instanceof Error ? error.message : String(error)}`,
            error
        )
    }

    private rememberNoVerdictMerge(opId: string): void {
        this.noVerdictMergeOps.delete(opId)
        this.noVerdictMergeOps.add(opId)
        if (this.noVerdictMergeOps.size > NO_VERDICT_MERGE_OPS_LIMIT) {
            const [earliest] = this.noVerdictMergeOps
            this.noVerdictMergeOps.delete(earliest)
        }
    }

    private teamHasUnwrittenOps(teamId: number): boolean {
        for (const entry of this.entries.values()) {
            if (entry.teamId === teamId && (entry.lane.length > 0 || entry.writing !== null || entry.queued > 0)) {
                return true
            }
        }
        return false
    }

    private settleSamePersonMerge(
        request: MergePersonsRequest,
        opId: string,
        participants: Map<string, string | null>,
        batchId: number
    ): MergePersonsResult | null {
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
        if (this.tombstones.has(personKey)) {
            personhogStoreSamePersonMergeCounter.inc({ action: 'sent_stale_generation' })
            return null
        }
        // The resolve is fresh, so it replaces whatever this session held for the named ids.
        const entry = this.entries.get(personKey)
        for (const distinctId of participants.keys()) {
            if (entry !== undefined) {
                this.edges.set(`${teamId}:${distinctId}`, { personKey, lastBatch: batchId })
            } else {
                this.edges.delete(`${teamId}:${distinctId}`)
            }
        }
        personhogStoreSamePersonMergeCounter.inc({ action: 'settled' })
        const survivor = entry?.view ?? null
        return {
            survivor: survivor === null ? null : snapshot(survivor),
            results: request.sources.map((source) => ({
                sourceDistinctId: source.distinctId,
                outcome: 'noop_same_person',
                sourcePersonId: null,
                settled: true,
            })),
            identityAnswered: false,
        }
    }

    private async resolveMergeParticipants(teamId: number, distinctIds: string[]): Promise<Map<string, string | null>> {
        try {
            const answers = await this.resolve(
                'merge_participants',
                distinctIds.map((distinctId) => ({ teamId, distinctId }))
            )
            return new Map(answers.map((answer) => [answer.distinctId, answer.person?.id ?? null]))
        } catch (error) {
            personhogStoreMergeDrainCounter.inc({ action: 'resolve_failed' })
            throw new PersonMergeCallFailedError(
                `personhog merge drain resolve failed: ${error instanceof Error ? error.message : String(error)}`,
                error
            )
        }
    }

    private async drainBeforeMerge(teamId: number, personKeys: Set<string>, opId: string): Promise<void> {
        const owed = [...personKeys]
            .map((personKey) => this.entries.get(personKey))
            .filter(
                (entry): entry is Entry =>
                    entry !== undefined && (entry.lane.length > 0 || entry.writing !== null || entry.queued > 0)
            )
        const results = await Promise.allSettled(owed.map((entry) => this.enqueueWrite(entry, null)))
        for (const result of results) {
            if (result.status !== 'rejected') {
                continue
            }
            const error = result.reason
            if (error instanceof PersonhogFencedError) {
                // Our own fence is an interrupted delivery of this merge, which the saga call resumes.
                if (error.fencingOpId === opId) {
                    personhogStoreMergeDrainCounter.inc({ action: 'lane_fenced_own' })
                    continue
                }
                personhogStoreMergeDrainCounter.inc({ action: 'lane_claimed' })
                throw new PersonClaimedByLifecycleOpError(
                    `person held by lifecycle op ${error.fencingOpId ?? 'unknown'} during a merge drain`,
                    teamId
                )
            }
            throw new PersonMergeCallFailedError(
                `personhog pre-merge write failed: ${error instanceof Error ? error.message : String(error)}`,
                error
            )
        }
    }

    /** Evicts clean state no open batch can have touched; unwritten ops stay until written. */
    releaseBatch(batchId: number): void {
        this.openBatches.delete(batchId)
        let oldestOpen = Infinity
        for (const open of this.openBatches) {
            oldestOpen = Math.min(oldestOpen, open)
        }
        for (const [key, entry] of this.entries) {
            if (
                entry.lastBatch < oldestOpen &&
                entry.lane.length === 0 &&
                entry.writing === null &&
                entry.queued === 0 &&
                entry.loading === null
            ) {
                this.entries.delete(key)
            }
        }
        for (const [key, edge] of this.edges) {
            if (edge.lastBatch < oldestOpen) {
                this.edges.delete(key)
            }
        }
    }

    getFlushStats(): BatchWritingStoreFlushStats {
        let dirtyEntryCount = 0
        for (const entry of this.entries.values()) {
            if (entry.lane.length > 0) {
                dirtyEntryCount += 1
            }
        }
        return {
            dirtyEntryCount,
            referencedBatchCount: this.openBatches.size,
            cacheEntryCount: this.entries.size,
        }
    }

    shutdown(): Promise<void> {
        const unwritten = [...this.entries.values()].filter((entry) => entry.lane.length > 0).length
        if (unwritten > 0) {
            return Promise.reject(new Error(`PersonSession shut down with ${unwritten} lanes holding unwritten ops`))
        }
        return Promise.resolve()
    }
}

/** A fold that skipped or failed to settle any source aborts to the sequential path. */
function foldAbortReason(result: MergeSagaResult): MergeFoldAbortReason | null {
    const outcomes = result.results
    if (outcomes.some((source) => source.outcome === 'skipped_move_limit')) {
        return 'limit'
    }
    if (outcomes.some((source) => source.outcome === 'skipped_conflict' || source.settled === false)) {
        return 'conflict'
    }
    if (outcomes.some((source) => source.outcome === 'skipped_refused')) {
        return 'refused'
    }
    // Error without a merged source can only be an abort, because completion implies a source folded.
    const merged = outcomes.some((source) => source.outcome === 'merged')
    if (!merged && outcomes.some((source) => source.outcome === 'error')) {
        return 'error'
    }
    return null
}

export class PersonBatch {
    constructor(
        private readonly session: PersonSession,
        public readonly batchId: number
    ) {}

    observe(teamId: number, distinctId: string): Promise<InternalPerson | null> {
        return this.session.observe(teamId, distinctId, this.batchId)
    }

    apply(teamId: number, distinctId: string, ops: EventOps, creation: PersonCreation): Promise<InternalPerson> {
        return this.session.apply(teamId, distinctId, ops, creation, this.batchId)
    }

    merge(request: MergePersonsRequest): Promise<MergePersonsResult> {
        return this.session.mergePersons(request, this.batchId)
    }

    prefetch(keys: { teamId: number; distinctId: string; needsDocument: boolean }[]): void {
        this.session.prefetch(keys, this.batchId)
    }
}
