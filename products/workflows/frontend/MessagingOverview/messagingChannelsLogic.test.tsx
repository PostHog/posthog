import { MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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
    mail_from_subdomain?: string
}

type Reply = [number, unknown]

const SENDERS: Sender[] = Array.from({ length: 9 }, (_, index) => ({ domain: `mail${index}.example.com` }))
const FAILED = "Couldn't check the DNS records."

function domainStatus(verified: boolean): EmailDomainStatusApi {
    return {
        status: verified ? 'verified' : 'pending',
        verified,
        checked_at: '2026-12-02T09:00:00Z',
        steps: [],
        records: [
            {
                kind: 'dkim',
                hostname: 'key._domainkey.example.com',
                type: 'CNAME',
                value: 'key.dkim.example.com',
                priority: null,
                status: verified ? 'verified' : 'pending',
            },
        ],
    }
}

describe('messagingChannelsLogic', () => {
    let senders: Sender[]
    let checks: { id: number; teamId: number; refresh: boolean }[]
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
                        results: senders.map(({ domain, verified, mail_from_subdomain }, index) => ({
                            id: index + 1,
                            kind: 'email',
                            config: {
                                domain,
                                email: `hello@${domain}`,
                                name: 'Example',
                                verified,
                                mail_from_subdomain,
                            },
                            display_name: `hello@${domain}`,
                            errors: '',
                            created_at: '2026-11-02T09:00:00Z',
                            created_by: null,
                        })),
                    },
                ],
                '/api/projects/:team_id/integrations/:id/email/status/': ({ params, request }) => {
                    const check = {
                        id: Number(params.id),
                        teamId: Number(params.team_id),
                        refresh: new URL(request.url).searchParams.get('refresh') === 'true',
                    }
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

    function renderCard(): () => void {
        const { unmount } = render(
            <Provider>
                <DomainCheckCard />
            </Provider>
        )
        return unmount
    }

    function row(domain: string): string | null {
        return screen.queryByText(domain)?.closest('li')?.textContent ?? null
    }

    async function shownDomains(): Promise<string[]> {
        const list = await waitFor(() => {
            const found = document.querySelector<HTMLElement>('[data-attr="messaging-hub-domain-checks"] ul')
            expect(found).not.toBeNull()
            return found as HTMLElement
        })
        return within(list)
            .getAllByRole('listitem')
            .map((item) => item.querySelector('.ph-no-capture')?.textContent ?? '')
    }

    /** Waits until no domain row shows a running first check and no Retry is waiting on its check. */
    async function checksShown(): Promise<void> {
        await waitFor(() => {
            const card = document.querySelector('[data-attr="messaging-hub-domain-checks"]')
            expect(card?.querySelector('ul')).toBeTruthy()
            expect(card?.querySelector('.LemonSkeleton')).toBeNull()
            expect(
                card?.querySelector('[data-attr="messaging-hub-domain-check-retry"][aria-disabled="true"]')
            ).toBeNull()
        })
    }

    function held(): { promise: Promise<void>; release: () => void } {
        let release = (): void => {}
        const promise = new Promise<void>((resolve) => {
            release = resolve
        })
        return { promise, release }
    }

    it('checks four domains at a time, shows every domain, and offers a retry on a failed check', async () => {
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

        renderCard()

        await waitFor(() => expect(checks).toHaveLength(SENDERS.length))
        await checksShown()
        expect([mostAtOnce, row('mail2.example.com'), row('mail0.example.com')]).toEqual([
            4,
            `mail2.example.com${FAILED}Retry`,
            'mail0.example.comSPF not set upDKIM verifiedDMARC not set up',
        ])
    })

    it('asks again only for a pending domain when the card shows again, and for a failed one on retry', async () => {
        reply = (id) => (id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(id !== 2)])
        const logic = messagingChannelsLogic()
        logic.mount()
        const unmount = renderCard()
        await waitFor(() => expect(checks).toHaveLength(SENDERS.length))
        await checksShown()
        unmount()
        const firstRound = checks.length
        reply = (id) => (id === 3 ? [500, { detail: 'Server error' }] : [200, domainStatus(true)])

        renderCard()
        await waitFor(() => expect(row('mail1.example.com')).toContain('DKIM verified'))
        await checksShown()
        reply = () => [200, domainStatus(true)]
        fireEvent.click(within(screen.getByText('mail2.example.com').closest('li') as HTMLElement).getByText('Retry'))

        await waitFor(() => expect(row('mail2.example.com')).toContain('DKIM verified'))
        expect(checks.slice(firstRound).map(({ id }) => id)).toEqual([2, 3])
        logic.unmount()
    })

    it('checks only new and changed senders after the integrations refresh, and drops a removed domain', async () => {
        renderCard()
        await waitFor(() => expect(checks).toHaveLength(SENDERS.length))
        await checksShown()
        const firstRound = checks.length

        senders = [
            { domain: 'mail0.example.com', verified: true },
            ...SENDERS.slice(1, 8),
            { domain: 'added.example.com' },
        ]
        integrationsLogic.actions.loadIntegrations()

        await waitFor(() => expect(screen.queryAllByText('DKIM verified')).toHaveLength(senders.length))
        await checksShown()
        expect([
            checks
                .slice(firstRound)
                .map(({ id }) => id)
                .sort(),
            await shownDomains(),
        ]).toEqual([[1, 9], senders.map(({ domain }) => domain)])
    })

    it.each<[string, Sender]>([
        ['verifies', { domain: 'mail0.example.com', verified: true }],
        ['changes the bounce subdomain of', { domain: 'mail0.example.com', mail_from_subdomain: 'bounce' }],
    ])(
        'checks a domain again when someone %s its sender, whether its check finished or still runs',
        async (_, changed) => {
            senders = [{ domain: 'mail0.example.com' }]
            const gate = held()
            let answered = 0
            reply = async () => {
                const first = answered === 0
                answered += 1
                if (first) {
                    await gate.promise
                }
                return [200, domainStatus(!first)]
            }
            renderCard()
            await waitFor(() => expect(checks).toHaveLength(1))

            senders = [changed]
            integrationsLogic.actions.loadIntegrations()
            await expectLogic(messagingChannelsLogic).toDispatchActions(['loadIntegrationsSuccess'])
            gate.release()
            await waitFor(() => expect(checks).toHaveLength(2))
            await waitFor(() => expect(row('mail0.example.com')).toContain('DKIM verified'))
            const afterInFlightChange = row('mail0.example.com')

            senders = [{ ...changed, mail_from_subdomain: 'mail' }]
            integrationsLogic.actions.loadIntegrations()

            await waitFor(() => expect(checks).toHaveLength(3))
            await waitFor(() => expect(row('mail0.example.com')).toContain('DKIM verified'))
            expect([afterInFlightChange, row('mail0.example.com'), checks.map(({ refresh }) => refresh)]).toEqual([
                expect.stringContaining('DKIM verified'),
                expect.stringContaining('DKIM verified'),
                [false, true, true],
            ])
        }
    )

    it('drops a check whose domain was removed, in flight or queued, so the removed domain never comes back', async () => {
        senders = SENDERS.slice(0, 5)
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        renderCard()
        await waitFor(() => expect(checks).toHaveLength(4))

        senders = SENDERS.slice(0, 3)
        integrationsLogic.actions.loadIntegrations()
        await expectLogic(messagingChannelsLogic).toDispatchActions(['loadIntegrationsSuccess'])
        gate.release()
        await waitFor(() => expect(screen.queryAllByText('DKIM verified')).toHaveLength(3))
        await checksShown()

        expect([checks.map(({ id }) => id), await shownDomains()]).toEqual([
            [1, 2, 3, 4],
            SENDERS.slice(0, 3).map(({ domain }) => domain),
        ])
    })

    it("ignores the old project's late checks after a project switch, and checks the new one", async () => {
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        renderCard()
        await waitFor(() => expect(checks).toHaveLength(4))
        const otherTeamId = MOCK_TEAM_ID + 1

        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: otherTeamId })
        gate.release()
        await expectLogic(messagingChannelsLogic).toFinishAllListeners()
        const verifiedAfterSwitch = screen.queryAllByText('DKIM verified').length
        integrationsLogic.actions.loadIntegrations()
        await expectLogic(messagingChannelsLogic).toDispatchActions(['loadIntegrationsSuccess'])
        messagingChannelsLogic.actions.ensureDomainStatuses(otherTeamId)

        await waitFor(() => expect(screen.queryAllByText('DKIM verified')).toHaveLength(SENDERS.length))
        expect([verifiedAfterSwitch, checks.filter(({ teamId }) => teamId === MOCK_TEAM_ID).length]).toEqual([0, 4])
        expect(new Set(checks.slice(4).map(({ teamId }) => teamId))).toEqual(new Set([otherTeamId]))
    })

    it('starts no more checks once the card goes away', async () => {
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }
        const unmount = renderCard()
        await waitFor(() => expect(checks).toHaveLength(4))

        unmount()
        gate.release()
        // A fresh card checks every domain again. Its answers come after the released ones, so by the time it shows
        // them, the old checks have answered and any check they started has been asked for.
        renderCard()

        await waitFor(() => expect(screen.queryAllByText('DKIM verified')).toHaveLength(SENDERS.length))
        expect(checks).toHaveLength(4 + SENDERS.length)
    })

    it('hides the old result of a domain whose bounce subdomain changes until its new check answers', async () => {
        senders = [{ domain: 'mail0.example.com', verified: true }]
        renderCard()
        await waitFor(() => expect(row('mail0.example.com')).toContain('DKIM verified'))
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(false)]
        }

        senders = [{ domain: 'mail0.example.com', verified: true, mail_from_subdomain: 'bounce' }]
        integrationsLogic.actions.loadIntegrations()

        await waitFor(() => expect(checks).toHaveLength(2))
        const card = document.querySelector('[data-attr="messaging-hub-domain-checks"]') as HTMLElement
        const whileChecking = [
            row('mail0.example.com'),
            card.querySelector('.LemonSkeleton') !== null,
            card.querySelector('.text-success') !== null,
        ]
        gate.release()
        await waitFor(() => expect(row('mail0.example.com')).toContain('DKIM pending'))
        expect([whileChecking, checks.map(({ refresh }) => refresh)]).toEqual([
            ['mail0.example.comLoading…', true, false],
            [false, true],
        ])
    })

    it('skips the status cache on Retry, but not on the first check', async () => {
        senders = SENDERS.slice(0, 1)
        reply = () => [500, { detail: 'Server error' }]
        renderCard()
        const retry = await screen.findByText('Retry')
        reply = () => [200, domainStatus(true)]

        fireEvent.click(retry)

        await waitFor(() => expect(row('mail0.example.com')).toContain('DKIM verified'))
        expect(checks.map(({ refresh }) => refresh)).toEqual([false, true])
    })

    it('disables Retry on a failed domain check while the check runs again', async () => {
        senders = SENDERS.slice(0, 1)
        reply = () => [500, { detail: 'Server error' }]
        renderCard()
        const retry = await screen.findByText('Retry')
        const gate = held()
        reply = async () => {
            await gate.promise
            return [200, domainStatus(true)]
        }

        fireEvent.click(retry)

        await waitFor(() => expect(retry.closest('button')).toHaveAttribute('aria-disabled', 'true'))
        gate.release()
        await waitFor(() => expect(screen.queryByText('Retry')).not.toBeInTheDocument())
        expect([row('mail0.example.com'), checks.map(({ id }) => id)]).toEqual([
            'mail0.example.comSPF not set upDKIM verifiedDMARC not set up',
            [1, 1],
        ])
    })
})
