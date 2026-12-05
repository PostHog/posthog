import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { messagingChannelsLogic } from './messagingChannelsLogic'

const DOMAINS = Array.from({ length: 9 }, (_, index) => `mail${index}.example.com`)

describe('messagingChannelsLogic', () => {
    it('checks a few email domains at a time and still reports every domain', async () => {
        let running = 0
        let mostAtOnce = 0
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': () => [
                    200,
                    {
                        count: DOMAINS.length,
                        next: null,
                        previous: null,
                        results: DOMAINS.map((domain, index) => ({
                            id: index + 1,
                            kind: 'email',
                            config: { domain, email: `hello@${domain}`, name: 'Example' },
                            display_name: `hello@${domain}`,
                            errors: '',
                            created_at: '2026-11-02T09:00:00Z',
                            created_by: null,
                        })),
                    },
                ],
                '/api/projects/:team_id/integrations/:id/email/status/': async ({ params }) => {
                    running += 1
                    mostAtOnce = Math.max(mostAtOnce, running)
                    await Promise.resolve()
                    await Promise.resolve()
                    running -= 1
                    return Number(params.id) === 3 ? [500, { detail: 'Server error' }] : [200, { status: 'success' }]
                },
            },
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess'])

        expect(mostAtOnce).toBe(4)
        expect(Object.keys(logic.values.domainStatuses).sort()).toEqual([...DOMAINS].sort())
        expect(logic.values.domainStatuses['mail2.example.com']).toBeNull()
        logic.unmount()
    })
})
