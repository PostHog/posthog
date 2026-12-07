import { MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { messagingChannelsLogic } from './messagingChannelsLogic'
import { DomainCheckCard } from './sections/health/DomainCheckCard'

jest.mock('posthog-js')

interface Sender {
    domain: string
    verified?: boolean
}

type Reply = [number, unknown]

const SENDERS: Sender[] = Array.from({ length: 9 }, (_, index) => ({ domain: `mail${index}.example.com` }))

function domainStatus(verified: boolean): EmailDomainStatusApi {
    return {
        status: verified ? 'verified' : 'pending',
        verified,
        checked_at: '2026-12-02T09:00:00Z',
        steps: [],
        records: [],
    }
}

describe('messagingChannelsLogic', () => {
    let senders: Sender[]
    let checks: { id: number; teamId: number }[]
    let reply: (id: number, teamId: number) => Reply | Promise<Reply>

    beforeEach(() => {
        senders = SENDERS
        checks = []
        reply = () => [200, domainStatus(true)]
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': () => [
                    200,
                    {
                        count: senders.length,
                        next: null,
                        previous: null,
                        results: senders.map(({ domain, verified }, index) => ({
                            id: index + 1,
                            kind: 'email',
                            config: { domain, email: `hello@${domain}`, name: 'Example', verified },
                            display_name: `hello@${domain}`,
                            errors: '',
                            created_at: '2026-11-02T09:00:00Z',
                            created_by: null,
                        })),
                    },
                ],
                '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) => {
                    const check = { id: Number(params.id), teamId: Number(params.team_id) }
                    checks.push(check)
                    return reply(check.id, check.teamId)
                },
                '/api/projects/:team_id/hog_flows/messaging_overview/': () => [500, { detail: 'Server error' }],
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    async function mountAndCheck(): Promise<ReturnType<typeof messagingChannelsLogic.build>> {
        const logic = messagingChannelsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(logic.values.domainStatusesLoading).toBe(false))
        return logic
    }

    function held(): { promise: Promise<void>; release: () => void } {
        let release = (): void => {}
        const promise = new Promise<void>((resolve) => {
            release = resolve
        })
        return { promise, release }
    }

    it('checks no email domain until a view asks for the statuses', async () => {
        const logic = messagingChannelsLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess']).toFinishAllListeners()

        expect([checks, logic.values.domainStatuses]).toEqual([[], {}])
        logic.unmount()
    })

    it('checks four domains at a time, reports every domain, and leaves a failed check empty', async () => {
        let running = 0
        let mostAtOnce = 0
        reply = async (id) => {
            running += 1
            mostAtOnce = Math.max(mostAtOnce, running)
            await Promise.resolve()
            await Promise.resolve()
            running -= 1
            return id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(true)]
        }

        const logic = await mountAndCheck()

        expect([
            mostAtOnce,
            Object.keys(logic.values.domainStatuses).sort(),
            logic.values.domainStatuses['mail2.example.com'],
            logic.values.domainStatuses['mail0.example.com']?.verified,
        ]).toEqual([4, SENDERS.map(({ domain }) => domain).sort(), null, true])
        logic.unmount()
    })

    it('asks again only for a pending domain, and for a failed one when someone retries', async () => {
        reply = (id) => (id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(id !== 2)])
        const logic = await mountAndCheck()
        const firstRound = checks.length

        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(logic.values.domainStatusesLoading).toBe(false))
        const afterEnsure = checks.slice(firstRound).map(({ id }) => id)
        reply = () => [200, domainStatus(true)]
        logic.actions.retryDomainStatus('mail2.example.com')
        await waitFor(() => expect(logic.values.domainStatuses['mail2.example.com']?.verified).toBe(true))

        expect([afterEnsure, checks.slice(firstRound + afterEnsure.length).map(({ id }) => id)]).toEqual([[2], [3]])
        logic.unmount()
    })

    it('checks only new and changed senders after the integrations refresh, and forgets a removed domain', async () => {
        const logic = await mountAndCheck()
        const firstRound = checks.length

        senders = [
            { domain: 'mail0.example.com', verified: true },
            ...SENDERS.slice(1, 8),
            { domain: 'added.example.com' },
        ]
        integrationsLogic.actions.loadIntegrations()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        await waitFor(() => expect(logic.values.domainStatusesLoading).toBe(false))

        expect([
            checks
                .slice(firstRound)
                .map(({ id }) => id)
                .sort(),
            'mail8.example.com' in logic.values.domainStatuses,
            Object.keys(logic.values.domainStatuses).length,
        ]).toEqual([[1, 9], false, 9])
        logic.unmount()
    })

    it('drops a check whose domain was removed, in flight or queued, so the removed domain never comes back', async () => {
        senders = SENDERS.slice(0, 5)
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        const logic = messagingChannelsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toHaveLength(4))

        senders = SENDERS.slice(0, 3)
        await expectLogic(logic, () => integrationsLogic.actions.loadIntegrations()).toDispatchActions([
            'loadIntegrationsSuccess',
        ])
        gate.release()
        await waitFor(() => expect(logic.values.domainStatusesLoading).toBe(false))
        await expectLogic(logic).toFinishAllListeners()

        expect([checks.map(({ id }) => id), Object.keys(logic.values.domainStatuses).sort()]).toEqual([
            [1, 2, 3, 4],
            SENDERS.slice(0, 3).map(({ domain }) => domain),
        ])
        logic.unmount()
    })

    it('discards a check answered for senders that changed while it ran, and checks the new senders', async () => {
        senders = [{ domain: 'mail0.example.com' }]
        const gate = held()
        reply = async () => {
            const first = checks.length === 1
            if (first) {
                await gate.promise
            }
            return [200, domainStatus(!first)]
        }
        const logic = messagingChannelsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toHaveLength(1))

        senders = [{ domain: 'mail0.example.com', verified: true }]
        await expectLogic(logic, () => integrationsLogic.actions.loadIntegrations()).toDispatchActions([
            'loadIntegrationsSuccess',
        ])
        gate.release()
        await waitFor(() => expect(checks).toHaveLength(2))
        await waitFor(() => expect(logic.values.domainStatusesLoading).toBe(false))

        expect(logic.values.domainStatuses['mail0.example.com']?.verified).toBe(true)
        logic.unmount()
    })

    it("forgets the statuses on a project switch, ignores the old project's late checks, and checks the new one", async () => {
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        const logic = messagingChannelsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toHaveLength(4))
        const otherTeamId = MOCK_TEAM_ID + 1

        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: otherTeamId })
        gate.release()
        await expectLogic(logic).toFinishAllListeners()
        const afterSwitch = { ...logic.values.domainStatuses }
        await expectLogic(logic, () => integrationsLogic.actions.loadIntegrations()).toDispatchActions([
            'loadIntegrationsSuccess',
        ])
        logic.actions.ensureDomainStatuses(otherTeamId)
        await waitFor(() => expect(Object.keys(logic.values.domainStatuses)).toHaveLength(SENDERS.length))

        expect([afterSwitch, checks.filter(({ teamId }) => teamId === MOCK_TEAM_ID).length]).toEqual([{}, 4])
        expect(new Set(checks.slice(4).map(({ teamId }) => teamId))).toEqual(new Set([otherTeamId]))
        logic.unmount()
    })

    it('starts no more checks once the sender leaves Channels', async () => {
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        const logic = messagingChannelsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadIntegrationsSuccess'])
        logic.actions.ensureDomainStatuses(MOCK_TEAM_ID)
        await waitFor(() => expect(checks).toHaveLength(4))

        logic.unmount()
        gate.release()
        await expectLogic(logic).toFinishAllListeners()

        expect(checks).toHaveLength(4)
    })

    it('offers a retry on a failed domain check, and shows the domain checking until it answers', async () => {
        senders = SENDERS.slice(0, 1)
        reply = () => [500, { detail: 'Server error' }]
        render(
            <Provider>
                <DomainCheckCard />
            </Provider>
        )
        const retry = await screen.findByText('Retry')
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }

        fireEvent.click(retry)

        await waitFor(() => expect(retry.closest('button')).toHaveClass('LemonButton--loading'))
        gate.release()
        await waitFor(() => expect(screen.queryByText('Retry')).not.toBeInTheDocument())
        expect([screen.getByText('DKIM not set up'), checks.map(({ id }) => id)]).toEqual([expect.anything(), [1, 1]])
    })
})
