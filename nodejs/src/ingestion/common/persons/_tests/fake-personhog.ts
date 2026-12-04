import { DateTime } from 'luxon'

import {
    DistinctIdKey,
    GetOrCreatePersonEntry,
    GetOrCreatePersonOutcome,
    MergeSagaRequest,
    MergeSagaResult,
} from '~/common/personhog/identity'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import {
    FoldedPersonUpdate,
    PersonIdentity,
    PersonhogFencedError,
    PersonhogPersonNotFoundError,
} from '~/common/personhog/persons'
import { uuidFromDistinctId } from '~/ingestion/common/persons/person-uuid'
import { Properties } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

/** The leader's list of properties that change too often to warrant a write alone (person_update.rs). */
const FILTERED_PERSON_UPDATE_PROPERTIES = new Set([
    '$current_url',
    '$pathname',
    '$referring_domain',
    '$referrer',
    '$screen_height',
    '$screen_width',
    '$viewport_height',
    '$viewport_width',
    '$browser',
    '$browser_version',
    '$device_type',
    '$raw_user_agent',
    '$os',
    '$os_name',
    '$os_version',
    '$geoip_postal_code',
    '$geoip_time_zone',
    '$geoip_latitude',
    '$geoip_longitude',
    '$geoip_accuracy_radius',
    '$geoip_subdivision_1_code',
    '$geoip_subdivision_1_name',
    '$geoip_subdivision_2_code',
    '$geoip_subdivision_2_name',
    '$geoip_subdivision_3_code',
    '$geoip_subdivision_3_name',
    '$geoip_city_confidence',
    '$geoip_country_confidence',
    '$geoip_postal_code_confidence',
    '$geoip_subdivision_1_confidence',
    '$geoip_subdivision_2_confidence',
])

const NO_PERSON_UPDATE_EVENTS = new Set(['$exception', '$$heatmap'])

export type FakePersonhogMethod =
    | 'resolvePersonsByDistinctIds'
    | 'resolvePersonIdsByDistinctIds'
    | 'fetchPersonById'
    | 'updatePersonProperties'
    | 'getOrCreatePersonByDistinctId'
    | 'mergePersons'

export type LeaderVerdict = 'updated' | 'no_change' | 'filtered_only'

/** Per-call latency in milliseconds; zero still yields to the event loop once. */
export interface FakePersonhogLatency {
    identity: number
    leaderRead: number
    leaderWrite: number
    merge: number
}

const ZERO_LATENCY: FakePersonhogLatency = { identity: 0, leaderRead: 0, leaderWrite: 0, merge: 0 }

interface StoredPerson {
    person: InternalPerson
    distinctIds: Set<string>
}

function isEqual(a: unknown, b: unknown): boolean {
    return JSON.stringify(a) === JSON.stringify(b)
}

function copy(person: InternalPerson): InternalPerson {
    return { ...person, properties: structuredClone(person.properties) }
}

function identityOf(person: InternalPerson): PersonIdentity {
    const { properties: _properties, ...identity } = person
    return { ...identity }
}

export class FakePersonhog {
    readonly calls: Record<FakePersonhogMethod, number> = {
        resolvePersonsByDistinctIds: 0,
        resolvePersonIdsByDistinctIds: 0,
        fetchPersonById: 0,
        updatePersonProperties: 0,
        getOrCreatePersonByDistinctId: 0,
        mergePersons: 0,
    }
    readonly verdicts: Record<LeaderVerdict, number> = { updated: 0, no_change: 0, filtered_only: 0 }
    /** Keys resolved across all resolve calls, to tell batched calls from per-key ones. */
    resolvedKeys = 0

    private persons = new Map<string, StoredPerson>()
    private edges = new Map<string, string>()
    private mergeOps = new Map<string, MergeSagaResult>()
    private nextPersonId = 1
    private failures = new Map<FakePersonhogMethod, Error[]>()
    private delays = new Map<FakePersonhogMethod, number[]>()
    /** Person id to the lifecycle op id holding it; writes bounce until a merge under that op id runs. */
    private fences = new Map<string, string>()
    private writeFailures = new Map<string, Error[]>()
    private mergeGate: { entered: () => void; released: Promise<void> } | null = null

    constructor(private latency: FakePersonhogLatency = ZERO_LATENCY) {}

    asRepository(): PersonHogPersonWriteRepository {
        return this as unknown as PersonHogPersonWriteRepository
    }

    failNext(method: FakePersonhogMethod, error: Error): void {
        const queue = this.failures.get(method) ?? []
        queue.push(error)
        this.failures.set(method, queue)
    }

    delayNext(method: FakePersonhogMethod, ms: number): void {
        const queue = this.delays.get(method) ?? []
        queue.push(ms)
        this.delays.set(method, queue)
    }

    /** Writes to the person bounce as fenced until a merge under `opId` runs, as a saga in progress holds it. */
    fence(personId: string, opId: string): void {
        this.fences.set(personId, opId)
    }

    failNextWriteTo(personId: string, error: Error): void {
        const queue = this.writeFailures.get(personId) ?? []
        queue.push(error)
        this.writeFailures.set(personId, queue)
    }

    /**
     * Holds the next merge call at the door: `entered` resolves once the call arrives, and the merge runs
     * only after `release`.
     */
    holdNextMerge(): { entered: Promise<void>; release: () => void } {
        let entered!: () => void
        let release!: () => void
        const enteredPromise = new Promise<void>((resolve) => (entered = resolve))
        const released = new Promise<void>((resolve) => (release = resolve))
        this.mergeGate = { entered, released }
        return { entered: enteredPromise, release }
    }

    resetCounters(): void {
        for (const method of Object.keys(this.calls) as FakePersonhogMethod[]) {
            this.calls[method] = 0
        }
        for (const verdict of Object.keys(this.verdicts) as LeaderVerdict[]) {
            this.verdicts[verdict] = 0
        }
        this.resolvedKeys = 0
    }

    /** Creates a person directly, outside the counted verbs. */
    seed(teamId: number, distinctIds: string[], properties: Properties = {}, isIdentified = false): InternalPerson {
        const person = this.insertPerson(teamId, distinctIds[0], properties, Date.now(), isIdentified)
        for (const distinctId of distinctIds.slice(1)) {
            this.attach(teamId, distinctId, person.id)
        }
        return copy(person)
    }

    deletePerson(teamId: number, personId: string): void {
        const stored = this.persons.get(personId)
        if (!stored) {
            return
        }
        for (const distinctId of stored.distinctIds) {
            this.edges.delete(`${teamId}:${distinctId}`)
        }
        this.persons.delete(personId)
    }

    personOf(teamId: number, distinctId: string): InternalPerson | null {
        const personId = this.edges.get(`${teamId}:${distinctId}`)
        const stored = personId === undefined ? undefined : this.persons.get(personId)
        return stored ? copy(stored.person) : null
    }

    snapshot(): { person: InternalPerson; distinctIds: string[] }[] {
        return [...this.persons.values()].map((stored) => ({
            person: copy(stored.person),
            distinctIds: [...stored.distinctIds].sort(),
        }))
    }

    async resolvePersonsByDistinctIds(
        keys: DistinctIdKey[]
    ): Promise<{ teamId: number; distinctId: string; person: PersonIdentity | null }[]> {
        await this.enter('resolvePersonsByDistinctIds', this.latency.identity)
        this.resolvedKeys += keys.length
        return keys.map(({ teamId, distinctId }) => {
            const stored = this.storedFor(teamId, distinctId)
            return { teamId, distinctId, person: stored ? identityOf(stored.person) : null }
        })
    }

    async resolvePersonIdsByDistinctIds(
        keys: DistinctIdKey[]
    ): Promise<{ teamId: number; distinctId: string; personId: string | null }[]> {
        await this.enter('resolvePersonIdsByDistinctIds', this.latency.identity)
        this.resolvedKeys += keys.length
        return keys.map(({ teamId, distinctId }) => ({
            teamId,
            distinctId,
            personId: this.edges.get(`${teamId}:${distinctId}`) ?? null,
        }))
    }

    async fetchPersonById(teamId: number, personId: string): Promise<InternalPerson | null> {
        await this.enter('fetchPersonById', this.latency.leaderRead)
        const stored = this.persons.get(personId)
        return stored && stored.person.team_id === teamId ? copy(stored.person) : null
    }

    async updatePersonProperties(
        update: FoldedPersonUpdate
    ): Promise<{ person: InternalPerson | null; updated: boolean }> {
        await this.enter('updatePersonProperties', this.latency.leaderWrite)
        const failure = this.writeFailures.get(update.personId)?.shift()
        if (failure) {
            throw failure
        }
        const fencingOpId = this.fences.get(update.personId)
        if (fencingOpId !== undefined) {
            throw new PersonhogFencedError('person is fenced by a lifecycle op', update.personId, fencingOpId)
        }
        const stored = this.persons.get(update.personId)
        if (!stored || stored.person.team_id !== update.teamId) {
            throw new PersonhogPersonNotFoundError(
                `Person ${update.personId} not found by personhog (deleted or merged)`,
                update.personId
            )
        }
        const person = stored.person
        const verdict = this.applyUpdate(person, update)
        this.verdicts[verdict] += 1
        return { person: copy(person), updated: verdict === 'updated' }
    }

    async getOrCreatePersonByDistinctId(entry: GetOrCreatePersonEntry): Promise<GetOrCreatePersonOutcome> {
        await this.enter('getOrCreatePersonByDistinctId', this.latency.identity)
        const existing = this.storedFor(entry.teamId, entry.distinctId)
        if (existing) {
            return { created: false, person: identityOf(existing.person) }
        }
        const properties = { ...(entry.setOnceProperties ?? {}), ...(entry.setProperties ?? {}) }
        const person = this.insertPerson(
            entry.teamId,
            entry.distinctId,
            properties,
            entry.createdAtMs,
            entry.isIdentified ?? false
        )
        for (const distinctId of entry.extraDistinctIds ?? []) {
            if (!this.edges.has(`${entry.teamId}:${distinctId}`)) {
                this.attach(entry.teamId, distinctId, person.id)
            }
        }
        return { created: true, person: copy(person) }
    }

    async mergePersons(request: MergeSagaRequest): Promise<MergeSagaResult> {
        await this.enter('mergePersons', this.latency.merge)
        const gate = this.mergeGate
        if (gate !== null) {
            this.mergeGate = null
            gate.entered()
            await gate.released
        }
        // The call under the fencing op id resumes that saga, which completes and releases its fences.
        for (const [personId, opId] of this.fences) {
            if (opId === request.opId) {
                this.fences.delete(personId)
            }
        }
        const recorded = this.mergeOps.get(request.opId)
        if (recorded) {
            return recorded
        }
        const { teamId } = request
        const survivor = this.establishTarget(request)
        const results: MergeSagaResult['results'] = []
        const merged: InternalPerson[] = []
        for (const source of request.sources) {
            const sourceStored = this.storedFor(teamId, source.distinctId)
            if (!sourceStored) {
                this.attach(teamId, source.distinctId, survivor.id)
                results.push({
                    sourceDistinctId: source.distinctId,
                    outcome: 'attached',
                    sourcePersonId: null,
                    settled: true,
                })
                continue
            }
            if (sourceStored.person.id === survivor.id) {
                results.push({
                    sourceDistinctId: source.distinctId,
                    outcome: 'noop_same_person',
                    sourcePersonId: null,
                    settled: true,
                })
                continue
            }
            if (sourceStored.person.is_identified && !request.allowIdentifiedSources) {
                results.push({
                    sourceDistinctId: source.distinctId,
                    outcome: 'skipped_already_identified',
                    sourcePersonId: null,
                    settled: true,
                })
                continue
            }
            if (sourceStored.distinctIds.size > request.moveLimit) {
                results.push({
                    sourceDistinctId: source.distinctId,
                    outcome: 'skipped_move_limit',
                    sourcePersonId: null,
                    settled: true,
                })
                continue
            }
            merged.push(sourceStored.person)
            for (const distinctId of sourceStored.distinctIds) {
                this.attach(teamId, distinctId, survivor.id)
            }
            this.persons.delete(sourceStored.person.id)
            results.push({
                sourceDistinctId: source.distinctId,
                outcome: 'merged',
                sourcePersonId: sourceStored.person.id,
                settled: true,
            })
        }
        // Identity delivers the event's $set, $set_once and the identified flip to the survivor on every
        // verdict path: through the fold when a source merged, through a forced leader write otherwise.
        const flips =
            !survivor.is_identified &&
            results.some((result) =>
                ['merged', 'attached', 'noop_same_person', 'skipped_already_identified'].includes(result.outcome)
            )
        const pushes =
            merged.length > 0 ||
            flips ||
            Object.keys(request.eventSet).length > 0 ||
            Object.keys(request.eventSetOnce).length > 0
        if (pushes) {
            // Earlier sources beat later ones, the target beats all; the event's $set then overrides.
            const properties: Properties = {}
            for (const source of [...merged].reverse()) {
                Object.assign(properties, source.properties)
            }
            Object.assign(properties, survivor.properties)
            for (const [key, value] of Object.entries(request.eventSetOnce)) {
                if (!(key in properties)) {
                    properties[key] = value
                }
            }
            Object.assign(properties, request.eventSet)
            survivor.properties = properties
            for (const source of merged) {
                if (source.created_at < survivor.created_at) {
                    survivor.created_at = source.created_at
                }
                if (source.last_seen_at && (!survivor.last_seen_at || source.last_seen_at > survivor.last_seen_at)) {
                    survivor.last_seen_at = source.last_seen_at
                }
            }
            if (flips) {
                survivor.is_identified = true
            }
            survivor.version += 1
        }
        const result: MergeSagaResult = { survivor: pushes ? copy(survivor) : identityOf(survivor), results }
        this.mergeOps.set(request.opId, result)
        return result
    }

    /**
     * An unresolved target attaches to the first eligible source's person, as one-at-a-time identifies
     * would; with none, the target person is born.
     */
    private establishTarget(request: MergeSagaRequest): InternalPerson {
        const { teamId } = request
        const existing = this.storedFor(teamId, request.targetDistinctId)
        if (existing) {
            return existing.person
        }
        for (const source of request.sources) {
            const stored = this.storedFor(teamId, source.distinctId)
            if (!stored) {
                break
            }
            if (request.allowIdentifiedSources || !stored.person.is_identified) {
                this.attach(teamId, request.targetDistinctId, stored.person.id)
                return stored.person
            }
        }
        return this.insertPerson(
            teamId,
            request.targetDistinctId,
            { $creator_event_uuid: request.creatorEventUuid },
            request.createdAtMs,
            false
        )
    }

    private applyUpdate(person: InternalPerson, update: FoldedPersonUpdate): LeaderVerdict {
        let changed = false
        let promotes = false
        const next: Properties = { ...person.properties }
        if (!NO_PERSON_UPDATE_EVENTS.has(update.eventName)) {
            const promotesKey = (key: string): boolean =>
                update.forceUpdate === true || !FILTERED_PERSON_UPDATE_PROPERTIES.has(key)
            for (const [key, value] of Object.entries(update.setOnceProperties)) {
                if (person.properties[key] === undefined) {
                    changed = true
                    promotes ||= promotesKey(key)
                    next[key] = value
                }
            }
            let setPromotes = false
            const setChanges: [string, unknown][] = []
            for (const [key, value] of Object.entries(update.setProperties)) {
                if (!isEqual(person.properties[key], value)) {
                    setPromotes ||= person.properties[key] === undefined || promotesKey(key)
                    setChanges.push([key, value])
                }
            }
            for (const [key, value] of setChanges) {
                changed = true
                promotes ||= setPromotes
                next[key] = value
            }
            for (const key of update.unsetProperties) {
                if (key in person.properties) {
                    changed = true
                    promotes = true
                    delete next[key]
                }
            }
        }
        const identifies = update.isIdentified === true && !person.is_identified
        const lastSeen = update.lastSeenAtMs != null ? DateTime.fromMillis(update.lastSeenAtMs, { zone: 'utc' }) : null
        const seesLater = lastSeen !== null && (!person.last_seen_at || lastSeen > person.last_seen_at)
        if (!changed && !identifies && !seesLater) {
            return 'no_change'
        }
        if (!promotes && !identifies && !seesLater) {
            return 'filtered_only'
        }
        if (promotes) {
            person.properties = next
        }
        if (identifies) {
            person.is_identified = true
        }
        if (seesLater) {
            person.last_seen_at = lastSeen
        }
        person.version += 1
        return 'updated'
    }

    private async enter(method: FakePersonhogMethod, configuredMs: number): Promise<void> {
        this.calls[method] += 1
        const latencyMs = this.delays.get(method)?.shift() ?? configuredMs
        if (latencyMs > 0) {
            await new Promise((resolve) => setTimeout(resolve, latencyMs))
        } else {
            await Promise.resolve()
        }
        const failure = this.failures.get(method)?.shift()
        if (failure) {
            throw failure
        }
    }

    private storedFor(teamId: number, distinctId: string): StoredPerson | undefined {
        const personId = this.edges.get(`${teamId}:${distinctId}`)
        return personId === undefined ? undefined : this.persons.get(personId)
    }

    private insertPerson(
        teamId: number,
        distinctId: string,
        properties: Properties,
        createdAtMs: number,
        isIdentified: boolean
    ): InternalPerson {
        const person: InternalPerson = {
            id: String(this.nextPersonId++),
            team_id: teamId,
            uuid: uuidFromDistinctId(teamId, distinctId),
            properties: structuredClone(properties),
            is_user_id: null,
            is_identified: isIdentified,
            created_at: DateTime.fromMillis(createdAtMs, { zone: 'utc' }),
            version: 0,
            last_seen_at: null,
        }
        this.persons.set(person.id, { person, distinctIds: new Set() })
        this.attach(teamId, distinctId, person.id)
        return person
    }

    private attach(teamId: number, distinctId: string, personId: string): void {
        const key = `${teamId}:${distinctId}`
        const previous = this.edges.get(key)
        if (previous !== undefined) {
            this.persons.get(previous)?.distinctIds.delete(distinctId)
        }
        this.edges.set(key, personId)
        this.persons.get(personId)?.distinctIds.add(distinctId)
    }
}
