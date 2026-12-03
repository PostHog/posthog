import { createRouterTransport } from '@connectrpc/connect'

import { defaultConfig } from '~/common/config/config'
import { PersonHogService } from '~/common/generated/personhog/personhog/service/v1/service_pb'
import { ConsistencyLevel } from '~/common/generated/personhog/personhog/types/v1/common_pb'

import { PersonHogClient } from './client'
import { createConsistentPersonReader, createPersonHogClient } from './index'

describe('createPersonHogClient', () => {
    it('builds no client for an empty target address, even when the default address is set', () => {
        const config = { ...defaultConfig, PERSONHOG_ENABLED: true, PERSONHOG_ADDR: 'replica-router:50052' }

        expect(createPersonHogClient(config, { addr: '', clientName: 'test-leader' })).toBeNull()
    })
})

describe('createConsistentPersonReader', () => {
    const config = { ...defaultConfig, PERSONHOG_ENABLED: true, PERSONHOG_ADDR: 'replica-router:50052' }

    it('reads through the given client as an eventual read when followers are asked for', async () => {
        const getPerson = jest.fn().mockResolvedValue({})
        const client = PersonHogClient.fromTransport(
            createRouterTransport(({ service }) => service(PersonHogService, { getPerson }))
        )

        const reader = createConsistentPersonReader(
            { ...config, PERSONHOG_LEADER_ADDR: 'leader-router:50052' },
            client,
            'test',
            true
        )
        await reader?.fetchPersonById(7, '42')

        expect(getPerson).toHaveBeenCalledTimes(1)
        expect(getPerson.mock.calls[0][0]).toMatchObject({
            teamId: 7n,
            personId: 42n,
            readOptions: { consistency: ConsistencyLevel.EVENTUAL },
        })
    })

    it('builds no reader without followers or a leader address', () => {
        const client = PersonHogClient.fromTransport(createRouterTransport(() => {}))

        expect(createConsistentPersonReader(config, client, 'test', false)).toBeUndefined()
    })
})
