import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { Provider } from 'kea'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TransactionalEmailStatsRowApi } from 'products/messaging/frontend/generated/api.schemas'

import { ChannelsSection } from './ChannelsSection'
import { STATS_GROUP_LIMIT } from './domainVolumeLogic'

jest.mock('posthog-js')

const DOMAINS = ['mail.example.com', 'quiet.example.com']

function statsRow(key: string, sent: number, failed: number): TransactionalEmailStatsRowApi {
    return {
        key,
        label: key,
        template_id: null,
        code_email_id: null,
        sent,
        delivered: sent,
        bounced: 0,
        complained: 0,
        opened: 0,
        clicked: 0,
        failed,
    }
}

const busyDomains = (count: number): TransactionalEmailStatsRowApi[] =>
    Array.from({ length: count }, (_, index) => statsRow(`busy${index}.example.com`, 1000, 0))

describe('domainVolumeLogic', () => {
    afterEach(() => {
        cleanup()
    })

    function shownSends(domain: string): string | null | undefined {
        const card = screen.getByText(domain).closest('li') as HTMLElement
        return within(card).getByText(/^(Transactional, 30 days|Not among the busiest domains)$/).parentElement
            ?.textContent
    }

    function shownTotal(): string | undefined {
        return screen.getByText('Transactional volume').nextElementSibling?.textContent ?? undefined
    }

    it.each<[string, [number, unknown], (string | boolean)[]]>([
        [
            'counts sent email of a domain whatever its case, and excludes failed sends',
            [200, { results: [statsRow('Mail.Example.com', 30, 3)] }],
            ['30Transactional, 30 days', '0Transactional, 30 days', '30', false],
        ],
        [
            'shows no count for a domain missing from a capped list',
            [200, { results: [statsRow('mail.example.com', 30, 3), ...busyDomains(STATS_GROUP_LIMIT - 1)] }],
            ['30Transactional, 30 days', '-Not among the busiest domains', '-', false],
        ],
        [
            'shows no count when the counts fail to load',
            [500, { detail: 'Server error' }],
            ['-Transactional, 30 days', '-Transactional, 30 days', '-', true],
        ],
    ])('%s', async (_, statsReply, expected) => {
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
                '/api/projects/:team_id/integrations/:id/email/status/': () => [500, { detail: 'Server error' }],
                '/api/projects/:team_id/transactional_email_log/stats/': () => statsReply,
                '/api/projects/:team_id/hog_flows/messaging_overview/': () => [500, { detail: 'Server error' }],
            },
        })
        initKeaTests()

        render(
            <Provider>
                <ChannelsSection />
            </Provider>
        )

        await waitFor(() =>
            expect([...DOMAINS.map(shownSends), shownTotal(), screen.queryByText("Couldn't load") !== null]).toEqual(
                expected
            )
        )
    })
})
