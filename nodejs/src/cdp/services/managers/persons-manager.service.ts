import { Code, ConnectError } from '@connectrpc/connect'
import { Counter } from 'prom-client'

import { ConsistentPersonReader, PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { TeamManager, isValidTeamId } from '~/common/utils/team-manager'
import { InternalPerson } from '~/types'

import { CyclotronPerson } from '../../types'
import { getPersonDisplayName } from '../../utils'

const CALLER_TAG = 'cdp/hogflow-person-enrichment'

// One failed leader read pauses the reads for every person, so a leader that stops answering costs one timeout.
const LEADER_READ_COOLDOWN_MS = 10_000

const consistentReadsCounter = new Counter({
    name: 'cdp_person_consistent_reads_total',
    help: 'Person lookups that needed properties from the personhog leader, by reason and outcome',
    labelNames: ['reason', 'outcome'],
})

export type PersonGetArgs = {
    teamId: number
    id: string
}

const toKey = (args: PersonGetArgs): string => `${args.teamId}:${args.id}`

const fromKey = (key: string): PersonGetArgs => {
    const [teamId, ...idParts] = key.split(':')
    return { teamId: Number(teamId), id: idParts.join(':') }
}

const fromValidKeys = (keys: string[]): PersonGetArgs[] =>
    keys.map(fromKey).filter(({ teamId }) => isValidTeamId(teamId))

export type PersonManagerPerson = {
    id: string
    // The bigint row id, where `id` is the uuid.
    int_id: string
    // Required properties that the leader did not have either, so each is asked for once per entry.
    absent_on_leader?: Set<string>
    properties: Record<string, any>
    team_id: number
    // Populated by fetchPersonsByPersonIds when the person has at least one distinct_id
    distinct_id?: string
}

export type PersonManagerPersonWithDistinctId = PersonManagerPerson & {
    distinct_id: string
}

export type PersonLookupOptions = {
    forceFresh?: boolean
    // Throw rather than fall back to the replica when the leader cannot be read, for a caller that would rather retry
    // than act on properties that may predate a change.
    requireLeaderRead?: boolean
    requiredProperties?: string[]
}

export class LeaderReadUnavailableError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'LeaderReadUnavailableError'
    }
}

function consistentReadReason(
    person: PersonManagerPerson,
    options: PersonLookupOptions | undefined
): 'force_fresh' | 'stub' | 'missing_property' | undefined {
    if (options?.forceFresh) {
        return 'force_fresh'
    }
    if (Object.keys(person.properties).length === 0) {
        return 'stub'
    }
    const missing = options?.requiredProperties?.some(
        (key) => !(key in person.properties) && !person.absent_on_leader?.has(key)
    )
    return missing ? 'missing_property' : undefined
}

export class PersonsManagerService {
    private lazyLoaderByPersonId: LazyLoader<PersonManagerPerson>
    private lazyLoaderByDistinctId: LazyLoader<PersonManagerPersonWithDistinctId>
    private leaderReadsInFlight = new Map<string, Promise<InternalPerson | null>>()
    private leaderReadsPausedUntil = 0
    // A router without a leader has nothing fresher than the replica, so a lookup that requires the leader uses it.
    private routerHasNoLeader = false

    constructor(
        private teamManager: TeamManager,
        private personRepository: PersonReadRepository,
        private siteUrl: string,
        private consistentPersonReader?: ConsistentPersonReader
    ) {
        this.lazyLoaderByPersonId = new LazyLoader({
            name: 'person_manager_lookup_by_person_id',
            loader: async (ids) => await this.fetchPersonsByPersonIds(ids),
            refreshAgeMs: 1000 * 60, // 1 minute, so that we don't hold stale person data for too long
        })
        this.lazyLoaderByDistinctId = new LazyLoader({
            name: 'person_manager_lookup_by_distinct_id',
            loader: async (ids) => await this.fetchPersonsByDistinctIds(ids),
            refreshAgeMs: 1000 * 60, // 1 minute, so that we don't hold stale person data for too long
        })
    }

    public clear(): void {
        this.lazyLoaderByPersonId.clear()
        this.lazyLoaderByDistinctId.clear()
    }

    public get hasConsistentReads(): boolean {
        return this.consistentPersonReader !== undefined
    }

    public async getCyclotronPerson(
        teamId: number,
        id: string,
        kind: 'distinct_id' | 'person_id',
        options?: PersonLookupOptions
    ): Promise<CyclotronPerson | null> {
        const key = toKey({ teamId, id })

        if (options?.forceFresh) {
            // Callers that would otherwise act on a stale read in a way nothing can correct later.
            if (kind === 'distinct_id') {
                this.lazyLoaderByDistinctId.markForRefresh(key)
            } else {
                this.lazyLoaderByPersonId.markForRefresh(key)
            }
        }

        const [team, dbPerson] = await Promise.all([
            this.teamManager.getTeam(teamId),
            kind === 'distinct_id' ? this.lazyLoaderByDistinctId.get(key) : this.lazyLoaderByPersonId.get(key),
        ])

        if (!dbPerson || !team) {
            return null
        }

        await this.refreshPropertiesFromLeader(dbPerson, options)

        return {
            id: dbPerson.id,
            properties: dbPerson.properties,
            name: getPersonDisplayName(team, id, dbPerson.properties),
            url: `${this.siteUrl}/project/${teamId}/person/${encodeURIComponent(id)}`,
            distinct_id: dbPerson.distinct_id,
        }
    }

    /** A new person is an empty stub on the replica until the writer applies its first properties. */
    private async refreshPropertiesFromLeader(
        person: PersonManagerPerson,
        options: PersonLookupOptions | undefined
    ): Promise<void> {
        if (!this.consistentPersonReader) {
            return
        }
        const reason = consistentReadReason(person, options)
        if (!reason) {
            return
        }
        if (Date.now() < this.leaderReadsPausedUntil) {
            consistentReadsCounter.inc({ reason, outcome: 'skipped' })
            if (options?.requireLeaderRead && !this.routerHasNoLeader) {
                throw new LeaderReadUnavailableError('Consistent person reads are paused')
            }
            return
        }

        try {
            const consistent = await this.readFromLeader(this.consistentPersonReader, person)
            consistentReadsCounter.inc({ reason, outcome: consistent ? 'found' : 'not_found' })
            if (!consistent && options?.requireLeaderRead) {
                throw new LeaderReadUnavailableError('The leader has no row for this person')
            }
            if (consistent) {
                // `person` is the cached entry, so a later lookup does not go back to older properties.
                person.properties = consistent.properties
            }
            for (const key of options?.requiredProperties ?? []) {
                if (!(key in person.properties)) {
                    ;(person.absent_on_leader ??= new Set()).add(key)
                }
            }
        } catch (error) {
            if (error instanceof LeaderReadUnavailableError) {
                throw error
            }
            // A failed consistent read must not fail the lookup.
            this.leaderReadsPausedUntil = Date.now() + LEADER_READ_COOLDOWN_MS
            this.routerHasNoLeader = error instanceof ConnectError && error.code === Code.Unimplemented
            consistentReadsCounter.inc({ reason, outcome: 'error' })
            logger.warn('[PersonManager]', 'Consistent person read failed, using the replica properties', {
                teamId: person.team_id,
                personId: person.id,
                error: String(error),
            })
            if (options?.requireLeaderRead && !this.routerHasNoLeader) {
                throw new LeaderReadUnavailableError('Consistent person read failed')
            }
        }
    }

    private readFromLeader(
        reader: ConsistentPersonReader,
        person: PersonManagerPerson
    ): Promise<InternalPerson | null> {
        const key = `${person.team_id}:${person.int_id}`
        let read = this.leaderReadsInFlight.get(key)
        if (!read) {
            read = reader
                .fetchPersonById(person.team_id, person.int_id, CALLER_TAG)
                .finally(() => this.leaderReadsInFlight.delete(key))
            this.leaderReadsInFlight.set(key, read)
        }
        return read
    }

    private async fetchPersonsByDistinctIds(
        ids: string[]
    ): Promise<Record<string, PersonManagerPersonWithDistinctId | undefined>> {
        const teamPersons = fromValidKeys(ids)

        logger.debug('[PersonManager]', 'Fetching persons', { teamPersons })

        const personRows = await this.personRepository.fetchPersonsByDistinctIds(
            teamPersons.map(({ teamId, id }) => ({ teamId, distinctId: id })),
            CALLER_TAG
        )

        // Map results back to the original keys
        const result: Record<string, PersonManagerPersonWithDistinctId | undefined> = {}

        for (const row of personRows) {
            const key = toKey({ teamId: row.team_id, id: row.distinct_id })

            result[key] = {
                id: row.uuid,
                int_id: row.id,
                properties: row.properties,
                team_id: row.team_id,
                distinct_id: row.distinct_id,
            }
        }

        return result
    }

    private async fetchPersonsByPersonIds(ids: string[]): Promise<Record<string, PersonManagerPerson | undefined>> {
        const teamPersons = fromValidKeys(ids)

        logger.debug('[PersonManager]', 'Fetching persons', { teamPersons })

        const personRows = await this.personRepository.fetchPersonsByPersonIds(
            teamPersons.map(({ teamId, id }) => ({ teamId, personId: id })),
            CALLER_TAG
        )

        // Fetch one distinct_id per person so callers that need to identify the user
        // (e.g. capture-based hog templates) can do so without a separate round-trip.
        // Grouping by team lets us call the single-team RPC once per team in the batch.
        const intIdsByTeam = new Map<number, string[]>()
        for (const row of personRows) {
            const list = intIdsByTeam.get(row.team_id) ?? []
            list.push(row.id)
            intIdsByTeam.set(row.team_id, list)
        }

        const distinctIdLookups = await Promise.all(
            [...intIdsByTeam].map(async ([teamId, intIds]) => {
                const map = await this.personRepository.fetchDistinctIdsForPersons(
                    teamId,
                    intIds,
                    { limitPerPerson: 1 },
                    CALLER_TAG
                )
                return { teamId, map }
            })
        )

        const distinctIdByTeamAndIntId = new Map<string, string>()
        for (const { teamId, map } of distinctIdLookups) {
            for (const [intId, distinctIds] of Object.entries(map)) {
                if (distinctIds.length > 0) {
                    distinctIdByTeamAndIntId.set(`${teamId}:${intId}`, distinctIds[0])
                }
            }
        }

        // Map results back to the original keys
        const result: Record<string, PersonManagerPerson | undefined> = {}

        for (const row of personRows) {
            const key = toKey({ teamId: row.team_id, id: row.uuid })

            result[key] = {
                id: row.uuid,
                int_id: row.id,
                properties: row.properties,
                team_id: row.team_id,
                distinct_id: distinctIdByTeamAndIntId.get(`${row.team_id}:${row.id}`),
            }
        }

        return result
    }
}
