import { GROUPS_OUTPUT, PERSONS_OUTPUT } from '~/common/outputs'
import { GroupFlushResult } from '~/ingestion/common/groups/group-store.interface'

import { AnalyticsStores, drainStores } from './analytics-ingestion'

describe('drainStores', () => {
    let stores: AnalyticsStores

    beforeEach(() => {
        stores = { personhogClientClosers: [] }
    })

    // groupStore.flush() returns its ClickHouse messages for the caller to produce. If the shutdown drain
    // did not produce them, entries flushed at shutdown would reach Postgres but never ClickHouse, and a
    // redelivery of the batch would find no property difference to regenerate the message from.
    it('produces ClickHouse messages returned by groupStore.flush() during shutdown cleanup', async () => {
        const flushResult: GroupFlushResult = {
            messages: [{ output: GROUPS_OUTPUT, value: Buffer.from('group-payload') }],
            teamId: 1,
            groupTypeIndex: 0,
            groupKey: 'test-group',
        }
        const groupStore = {
            flush: jest.fn().mockResolvedValue([flushResult]),
            shutdown: jest.fn().mockResolvedValue(undefined),
        }
        const ingestionOutputs = { produce: jest.fn().mockResolvedValue(undefined) }
        stores.groupStore = groupStore as any
        stores.ingestionOutputs = ingestionOutputs as any

        await drainStores(stores)

        expect(ingestionOutputs.produce).toHaveBeenCalledWith(GROUPS_OUTPUT, {
            key: null,
            value: flushResult.messages[0].value,
            teamId: flushResult.teamId,
        })
    })

    it('still drains the group store when the persons drain fails, and rethrows the failure', async () => {
        const personsStore = {
            flush: jest.fn().mockRejectedValue(new Error('persons flush failed')),
            shutdown: jest.fn().mockResolvedValue(undefined),
        }
        const groupStore = {
            flush: jest.fn().mockResolvedValue([]),
            shutdown: jest.fn().mockResolvedValue(undefined),
        }
        stores.pipelinePersonsStore = personsStore as any
        stores.groupStore = groupStore as any

        await expect(drainStores(stores)).rejects.toThrow('persons flush failed')

        expect(groupStore.flush).toHaveBeenCalledTimes(1)
        expect(groupStore.shutdown).toHaveBeenCalledTimes(1)
    })

    // In shadow mode only the pipeline's store writes both backends; the raw store writes Postgres only.
    it('drains the pipeline persons store at shutdown and produces its messages, not the raw Postgres store', async () => {
        const message = { output: PERSONS_OUTPUT, value: Buffer.from('person-payload') }
        const personsStore = {
            flush: jest.fn().mockResolvedValue([]),
            shutdown: jest.fn().mockResolvedValue(undefined),
        }
        const pipelinePersonsStore = {
            flush: jest.fn().mockResolvedValue([{ messages: [message], teamId: 1, distinctId: 'd1', uuid: 'u1' }]),
            shutdown: jest.fn().mockResolvedValue(undefined),
        }
        const ingestionOutputs = { produce: jest.fn().mockResolvedValue(undefined) }
        stores.personsStore = personsStore as any
        stores.pipelinePersonsStore = pipelinePersonsStore as any
        stores.ingestionOutputs = ingestionOutputs as any

        await drainStores(stores)

        expect(pipelinePersonsStore.flush).toHaveBeenCalledTimes(1)
        expect(personsStore.flush).not.toHaveBeenCalled()
        expect(ingestionOutputs.produce).toHaveBeenCalledWith(PERSONS_OUTPUT, {
            key: null,
            value: message.value,
            teamId: 1,
        })
        expect(pipelinePersonsStore.shutdown).toHaveBeenCalledTimes(1)
    })
})
