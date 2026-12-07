import { MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import { waitFor } from '@testing-library/react'
import { getContext } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { messagingChannelsLogic } from './messagingChannelsLogic'

const DOMAINS = Array.from({ length: 9 }, (_, index) => `mail${index}.example.com`)
const ADDED_DOMAIN = 'added.example.com'

function domainStatus(verified: boolean): EmailDomainStatusApi {
    return {
        status: verified ? 'verified' : 'pending',
        verified,
        checked_at: '2026-12-02T09:00:00Z',
        steps: [],
        records: [],
    }
}

function useIntegrationMocks(
    status: (id: number, teamId: number) => Promise<[number, unknown]>,
    domains: () => string[] = () => DOMAINS
): void {
    useMocks({
        get: {
            '/api/projects/:team_id/integrations/': () => [
                200,
                {
                    count: domains().length,
                    next: null,
                    previous: null,
                    results: domains().map((domain, index) => ({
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
            '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) =>
                status(Number(params.id), Number(params.team_id)),
        },
    })
}

describe('messagingChannelsLogic', () => {
    it('checks no email domain until a view asks for the statuses', async () => {
        let checks = 0
        useIntegrationMocks(async () => {
            checks += 1
            return [200, domainStatus(true)]
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess']).toFinishAllListeners()

        expect([checks, logic.values.domainStatuses]).toEqual([0, {}])
        logic.unmount()
    })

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
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)

        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess'])

        expect(mostAtOnce).toBe(4)
        expect(Object.keys(logic.values.domainStatuses).sort()).toEqual([...DOMAINS].sort())
        expect(logic.values.domainStatuses['mail2.example.com']).toBeNull()
        expect(logic.values.domainStatuses['mail0.example.com']?.verified).toBe(true)
        logic.unmount()
    })

    it('stops an earlier check when the integrations refresh, and shows only the newer statuses', async () => {
        const releases: (() => void)[] = []
        const helds = [0, 1].map(
            () =>
                new Promise<void>((resolve) => {
                    releases.push(resolve)
                })
        )
        let checks = 0
        useIntegrationMocks(async () => {
            checks += 1
            const first = checks <= 4
            await helds[first ? 0 : 1]
            return [200, domainStatus(!first)]
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toBe(4))

        logic.actions.loadDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toBe(8))
        const shown: [boolean, number][] = []
        const stopRecording = getContext().store.subscribe(() =>
            shown.push([logic.values.domainStatusesLoading, Object.keys(logic.values.domainStatuses).length])
        )
        releases[0]()
        releases[1]()
        await expectLogic(logic).toFinishAllListeners()
        stopRecording()

        expect([shown.filter(([loading]) => !loading), checks]).toEqual([[[false, DOMAINS.length]], 4 + DOMAINS.length])
        expect(Object.values(logic.values.domainStatuses).every((status) => status?.verified)).toBe(true)
        logic.unmount()
    })

    it('checks only a new domain when the integrations refresh, and every domain in another project', async () => {
        const checkedTeams: number[] = []
        let domains = DOMAINS
        useIntegrationMocks(
            async (id, teamId) => {
                checkedTeams.push(teamId)
                return id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(true)]
            },
            () => domains
        )
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess']).toFinishAllListeners()

        domains = [...DOMAINS, ADDED_DOMAIN]
        integrationsLogic.actions.loadIntegrations()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess', 'loadDomainStatusesSuccess'])
        await expectLogic(logic).toFinishAllListeners()
        const afterRefresh = checkedTeams.length
        const otherTeamId = MOCK_TEAM_ID + 1
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: otherTeamId })
        logic.actions.ensureDomainStatuses(otherTeamId)
        await expectLogic(logic).toDispatchActions(['loadDomainStatusesSuccess']).toFinishAllListeners()

        expect([
            afterRefresh,
            [...new Set(checkedTeams.slice(afterRefresh))],
            Object.keys(logic.values.domainStatuses).length,
        ]).toEqual([DOMAINS.length + 1, [otherTeamId], DOMAINS.length + 1])
        logic.unmount()
    })

    it('starts no more checks once the sender leaves Channels', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => {
            release = resolve
        })
        let checks = 0
        useIntegrationMocks(async () => {
            checks += 1
            await held
            return [200, domainStatus(true)]
        })
        initKeaTests()
        const logic = messagingChannelsLogic()
        logic.mount()
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toBe(4))

        logic.unmount()
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(checks).toBe(4)
    })
})
