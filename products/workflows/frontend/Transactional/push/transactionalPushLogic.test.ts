import { webcrypto } from 'crypto'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { pushDigest } from './pushContent'
import { transactionalPushLogic } from './transactionalPushLogic'

const ID = '0190f1d2-3c4b-7a5e-9f00-112233445566'
const PUBLISHED = { title: 'Your code', body: '{{ variables.code }}', channels: [3] }

describe('transactionalPushLogic', () => {
    let template: Record<string, any>
    let sendStatuses: number[]
    let sentKeys: (string | null)[]
    let sentDigests: unknown[]
    const originalCrypto = globalThis.crypto

    beforeEach(() => {
        template = { id: ID, name: 'Sign-in code', type: 'push', content: { push: PUBLISHED }, draft_content: null }
        sendStatuses = []
        sentKeys = []
        sentDigests = []
        useMocks({
            get: { '/api/projects/:team_id/messaging_templates/:id/': () => [200, template] },
            post: {
                '/api/projects/:team_id/messaging/send/push/': async ({ request }) => {
                    sentKeys.push(request.headers.get('Idempotency-Key'))
                    sentDigests.push(((await request.json()) as { confirmed_digest?: string }).confirmed_digest)
                    const status = sendStatuses.shift() ?? 200
                    return status === 200
                        ? [200, { message_id: `m-${sentKeys.length}` }]
                        : [status, { detail: 'delivery_unavailable' }]
                },
            },
        })
        // jsdom has no SubtleCrypto, which the test send uses to digest the template it shows.
        Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true })
        initKeaTests()
    })

    afterEach(() => {
        Object.defineProperty(globalThis, 'crypto', { value: originalCrypto, configurable: true })
    })

    async function mounted(): Promise<ReturnType<typeof transactionalPushLogic.build>> {
        const logic = transactionalPushLogic({ id: ID })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadTemplateSuccess'])
        return logic
    }

    it('opens a draft saved through the API, and discarding it goes back to the published version', async () => {
        template.draft_content = { push: { ...PUBLISHED, title: 'Your new code' } }
        const logic = await mounted()

        expect(logic.values.draft.title).toEqual('Your new code')
        expect(logic.values.hasChanges).toBe(true)

        logic.actions.discardChanges()
        expect(logic.values.draft.title).toEqual('Your code')
        expect(logic.values.hasChanges).toBe(false)
    })

    it('retries a failed test send with the same key, and uses a new key for the next test', async () => {
        const logic = await mounted()
        logic.actions.setTestDistinctId('user-1')
        logic.actions.setTestVariable('code', '123456')
        sendStatuses = [503]

        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()

        expect(sentKeys).toHaveLength(3)
        expect(sentKeys[0]).toBeTruthy()
        expect(sentKeys[1]).toEqual(sentKeys[0])
        expect(sentKeys[2]).not.toEqual(sentKeys[0])
        expect(sentDigests).toEqual(Array(3).fill(await pushDigest(template as any)))
    })

    it('uses a new key when the test changed after a failed send', async () => {
        const logic = await mounted()
        logic.actions.setTestDistinctId('user-1')
        sendStatuses = [503]

        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()
        logic.actions.setTestDistinctId('user-2')
        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()

        expect(sentKeys[1]).not.toEqual(sentKeys[0])
    })
})
