import { DateTime } from 'luxon'

import { PersonHogClient } from '~/common/personhog/client'
import { createIdentityClients } from '~/common/personhog/identity-clients'
import { PersonSession } from '~/ingestion/common/persons/person-session'
import { Properties } from '~/plugin-scaffold'
import { createPersonhogPersonsStore } from '~/servers/analytics-ingestion'
import { InternalPerson } from '~/types'

type StoreConfig = Parameters<typeof createPersonhogPersonsStore>[0]

export interface SeedPersonOptions {
    teamId: number
    distinctId: string
    extraDistinctIds?: string[]
    properties?: Properties
    isIdentified?: boolean
    createdAt?: DateTime
}

export interface PersonhogTestStores {
    /** A persons store built the way the ingestion server builds it. */
    openStore: (overrides?: Partial<StoreConfig>) => PersonSession
    /** Creates a person through identity directly, so the store under test reads it from PersonHog and not from a cache. */
    seedPerson: (options: SeedPersonOptions) => Promise<InternalPerson>
    /** What PersonHog holds for the distinct id now: identity's mapping and the leader's document, with nothing cached. */
    readPerson: (teamId: number, distinctId: string) => Promise<InternalPerson | null>
    close: () => void
}

export function createPersonhogTestStores(config: StoreConfig): PersonhogTestStores {
    const closers: Array<() => void> = []
    const openStore = (overrides: Partial<StoreConfig> = {}): PersonSession => {
        const personhog = createPersonhogPersonsStore({ ...config, ...overrides })
        closers.push(...personhog.closers)
        return personhog.store
    }
    const { identity, close: closeIdentity } = createIdentityClients({
        addr: config.PERSONHOG_IDENTITY_ADDR,
        useTls: config.PERSONHOG_TLS,
        timeoutMs: config.PERSONHOG_IDENTITY_TIMEOUT_MS,
        clientName: 'test-seed',
    })
    closers.push(closeIdentity)
    const router = PersonHogClient.fromConfig({
        addr: config.PERSONHOG_ADDR,
        useTls: config.PERSONHOG_TLS,
        timeoutMs: config.PERSONHOG_TIMEOUT_MS,
        clientName: 'test-read',
    })
    closers.push(() => router.close())
    return {
        openStore,
        seedPerson: async ({ teamId, distinctId, extraDistinctIds, properties, isIdentified, createdAt }) => {
            const result = await identity.getOrCreatePersonByDistinctId({
                teamId,
                distinctId,
                extraDistinctIds,
                eventName: '$create_person',
                setProperties: properties ?? {},
                createdAtMs: (createdAt ?? DateTime.utc()).toMillis(),
                isIdentified: isIdentified ?? false,
            })
            if (!result.created) {
                throw new Error(`distinct_id ${distinctId} already has a person`)
            }
            return result.person
        },
        readPerson: async (teamId, distinctId) => {
            const [resolved] = await identity.getPersonsByDistinctIds([{ teamId, distinctId }])
            if (!resolved?.person) {
                return null
            }
            return await router.persons.fetchPersonById(teamId, resolved.person.id, undefined, {
                consistency: 'strong',
            })
        },
        close: () => closers.splice(0).forEach((close) => close()),
    }
}
