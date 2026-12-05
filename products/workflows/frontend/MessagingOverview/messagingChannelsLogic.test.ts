import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { messagingChannelsLogic } from './messagingChannelsLogic'

const DOMAINS = Array.from({ length: 9 }, (_, index) => `mail${index}.example.com`)

function domainStatus(verified: boolean): EmailDomainStatusApi {
    return {
        status: verified ? 'verified' : 'pending',
        verified,
        checked_at: '2026-12-02T09:00:00Z',
        steps: [],
        records: [],
    }
}

function useIntegrationMocks(status: (id: number) => Promise<[number, unknown]>): void {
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
            '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) => status(Number(params.id)),
        },
    })
}

describe('messagingChannelsLogic', () => {
    it('checks a few email domains at a time and still reports every domain', async () => {
        let running = 0
        let mostAtOnce = 0
        useIntegrationMocks(async (id) => {
            running += 1
            mostAtOnce = Math.max(mostAtOnce, running)
            await Promise.resolve()
            await Promise.resolve()
            running -= 1
            return id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(true)]
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess'])

        expect(mostAtOnce).toBe(4)
        expect(Object.keys(logic.values.domainStatuses).sort()).toEqual([...DOMAINS].sort())
        expect(logic.values.domainStatuses['mail2.example.com']).toBeNull()
        expect(logic.values.domainStatuses['mail0.example.com']?.verified).toBe(true)
        logic.unmount()
    })

    it('stops an earlier check when the integrations refresh, and keeps the newer statuses', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => {
            release = resolve
        })
        let checks = 0
        useIntegrationMocks(async () => {
            checks += 1
            if (checks <= 4) {
                await held
                return [200, domainStatus(false)]
            }
            return [200, domainStatus(true)]
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()
        await waitFor(() => expect(checks).toBe(4))

        logic.actions.loadDomainStatuses()
        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess'])
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(checks).toBe(4 + DOMAINS.length)
        expect(Object.values(logic.values.domainStatuses).every((status) => status?.verified)).toBe(true)
        logic.unmount()
    })
})
