import { DateTime } from 'luxon'

import { createIdentityClients } from '~/common/personhog/identity-clients'
import { PersonhogPersonsStore } from '~/ingestion/common/persons/personhog-persons-store'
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
    openStore: (overrides?: Partial<StoreConfig>) => PersonhogPersonsStore
    /** Creates a person through identity directly, so the store under test reads it from PersonHog and not from a cache. */
    seedPerson: (options: SeedPersonOptions) => Promise<InternalPerson>
    close: () => void
}

export function createPersonhogTestStores(config: StoreConfig): PersonhogTestStores {
    const closers: Array<() => void> = []
    const openStore = (overrides: Partial<StoreConfig> = {}): PersonhogPersonsStore => {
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
        close: () => closers.splice(0).forEach((close) => close()),
    }
}
