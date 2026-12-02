import { DateTime } from 'luxon'

import { UUIDT } from '~/common/utils/utils'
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
    openStore: () => PersonhogPersonsStore
    /** Creates a person through a store of its own, so the store under test reads it from PersonHog and not from a cache. */
    seedPerson: (options: SeedPersonOptions) => Promise<InternalPerson>
    close: () => void
}

export function createPersonhogTestStores(config: StoreConfig): PersonhogTestStores {
    const closers: Array<() => void> = []
    const openStore = (): PersonhogPersonsStore => {
        const personhog = createPersonhogPersonsStore(config)
        closers.push(...personhog.closers)
        return personhog.store
    }
    return {
        openStore,
        seedPerson: async ({ teamId, distinctId, extraDistinctIds, properties, isIdentified, createdAt }) => {
            const store = openStore()
            const result = await store.createPerson(
                createdAt ?? DateTime.utc(),
                properties ?? {},
                teamId,
                null,
                isIdentified ?? false,
                new UUIDT().toString(),
                { distinctId },
                extraDistinctIds?.map((extraDistinctId) => ({ distinctId: extraDistinctId })),
                undefined,
                0
            )
            if (!result.success) {
                throw new Error(`Failed to create person with distinct_id ${distinctId}`)
            }
            await store.flush()
            return result.person
        },
        close: () => closers.splice(0).forEach((close) => close()),
    }
}
