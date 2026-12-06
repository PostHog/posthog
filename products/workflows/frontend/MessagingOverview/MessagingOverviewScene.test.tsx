import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider, getPluginContext } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { placeLinkAvailable } from '~/layout/today/places/todayPlaces'
import { AUTOMATE_PANE } from '~/layout/today/todayAutomate'
import { isPaneProductShown, paneProducts } from '~/layout/today/todayPaneProducts'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'
import type {
    MessagingCountsApi,
    MessagingFilterOptionApi,
    MessagingOverviewApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { messagingOverviewLogic } from './messagingOverviewLogic'
import { MessagingOverviewScene } from './MessagingOverviewScene'

const FLOW_1 = '0193a1b2-0000-7000-8000-000000000001'
const FLOW_2 = '0193a1b2-0000-7000-8000-000000000002'

const COUNTS: MessagingCountsApi = {
    email_sent: 0,
    email_delivered: 0,
    email_opened: 0,
    email_clicked: 0,
    email_bounced: 0,
    email_bounced_hard: 0,
    email_complained: 0,
    email_failed: 0,
    push_sent: 0,
    push_skipped: 0,
    push_failed: 0,
    push_opened: 0,
    workflow_conversions: 0,
}

const RANGES: Record<string, { buckets: number; interval: MessagingOverviewApi['interval']; hours: number }> = {
    '24h': { buckets: 24, interval: 'hour', hours: 1 },
    '7d': { buckets: 7, interval: 'day', hours: 24 },
    '30d': { buckets: 30, interval: 'day', hours: 24 },
    '90d': { buckets: 90, interval: 'day', hours: 24 },
}
const SENT_PER_BUCKET = 3
const END = Date.parse('2026-12-05T00:00:00Z')

const INTEGRATIONS = [
    {
        id: 11,
        kind: 'email',
        config: { domain: 'mail.example.com', email: 'hello@mail.example.com', name: 'Example' },
        display_name: 'hello@mail.example.com',
        errors: '',
        created_at: '2026-11-02T09:00:00Z',
        created_by: null,
    },
    {
        id: 13,
        kind: 'email',
        config: { domain: 'news.example.com', email: 'news@news.example.com', name: 'Example news' },
        display_name: 'news@news.example.com',
        errors: '',
        created_at: '2026-11-03T09:00:00Z',
        created_by: null,
    },
    {
        id: 12,
        kind: 'apns',
        config: { bundle_id: 'com.example.app', team_id: 'EXAMPLE123' },
        display_name: 'com.example.app',
        errors: '',
        created_at: '2026-11-04T09:00:00Z',
        created_by: null,
    },
]

const MAIL_DOMAIN_STATUS: EmailDomainStatusApi = {
    status: 'pending',
    verified: false,
    checked_at: '2026-12-05T08:00:00Z',
    steps: [
        { key: 'domain_added', state: 'done' },
        { key: 'records_found', state: 'pending' },
        { key: 'verified', state: 'pending' },
    ],
    records: [
        {
            kind: 'verification',
            hostname: '_amazonses.mail.example.com',
            type: 'TXT',
            value: 'verification-token',
            priority: null,
            status: 'verified',
        },
        {
            kind: 'spf',
            hostname: 'mail.example.com',
            type: 'TXT',
            value: 'v=spf1 include:amazonses.com ~all',
            priority: null,
            status: 'found',
        },
        {
            kind: 'mail_from_mx',
            hostname: 'feedback.mail.example.com',
            type: 'MX',
            value: 'feedback-smtp.us-east-1.amazonses.com',
            priority: 10,
            status: 'verified',
        },
        {
            kind: 'mail_from_spf',
            hostname: 'feedback.mail.example.com',
            type: 'TXT',
            value: 'v=spf1 include:amazonses.com ~all',
            priority: null,
            status: 'verified',
        },
        {
            kind: 'dkim',
            hostname: 'abc._domainkey.mail.example.com',
            type: 'CNAME',
            value: 'abc.dkim.amazonses.com',
            priority: null,
            status: 'verified',
        },
        {
            kind: 'dmarc',
            hostname: '_dmarc.mail.example.com',
            type: 'TXT',
            value: 'v=DMARC1; p=none;',
            priority: null,
            status: 'pending',
        },
    ],
}

function flow(index: number): string {
    return `0193a1b2-0000-7000-8000-${String(index).padStart(12, '0')}`
}

function optionsFor(ids: string[]): MessagingFilterOptionApi[] {
    return ids.map((workflow_id, index) => ({
        workflow_id,
        name: `Message ${index + 1}`,
        kind: 'workflow',
        channels: ['email'],
    }))
}

const SETUP_STEPS = [
    ['channel', 'Connect an email channel', '/workflows/onboarding?path=messaging&step=channel'],
    ['domain', 'Verify your sending domain', '/workflows/onboarding?path=messaging&step=domain'],
    ['opt-outs', 'Add opt-out categories', '/workflows/onboarding?path=messaging&step=opt-outs'],
    ['sending-rules', 'Set a frequency cap', '/settings/environment-workflows#workflows-frequency-cap'],
    ['email-template', 'Design your first email', '/workflows/library'],
    ['first-workflow', 'Create your first workflow', '/workflows/onboarding?path=messaging&step=journey'],
] as const

function overviewFor(
    range: string,
    options: MessagingFilterOptionApi[],
    workflowIds: string[],
    tab: string,
    offset: number,
    limit: number,
    flagged: ReadonlySet<string> = new Set()
): MessagingOverviewApi {
    const { buckets, interval, hours } = RANGES[range]
    const labels = Array.from({ length: buckets }, (_, i) =>
        new Date(END - (buckets - i) * hours * 3_600_000).toISOString()
    )
    const zeros = labels.map(() => 0)
    const sending = options
        .map((option, index) => ({
            ...option,
            flagged: flagged.has(option.workflow_id),
            paused: index % 10 === 9 || flagged.has(option.workflow_id),
        }))
        .filter((option) => workflowIds.length === 0 || workflowIds.includes(option.workflow_id))
    const paused = sending.filter((option) => option.paused).length
    const inTab = sending
        .filter(
            (option) =>
                tab === 'all' ||
                (tab === 'live' && !option.paused) ||
                (tab === 'paused' && option.paused) ||
                (tab === 'needs_attention' && option.flagged)
        )
        .sort(
            (a, b) =>
                a.name.toLowerCase().localeCompare(b.name.toLowerCase()) || a.workflow_id.localeCompare(b.workflow_id)
        )
    const perMessage = buckets * SENT_PER_BUCKET
    return {
        date_from: labels[0],
        date_to: new Date(END).toISOString(),
        interval,
        totals: { ...COUNTS, email_sent: perMessage * sending.length },
        previous_totals: COUNTS,
        sent_delta_pct: null,
        series: {
            labels,
            sent: labels.map(() => SENT_PER_BUCKET * sending.length),
            delivered: zeros,
            opened: zeros,
            clicked: zeros,
            workflow_conversions: zeros,
        },
        health: {
            status: sending.some((option) => option.flagged) ? 'warning' : 'healthy',
            status_reasons: sending.some((option) => option.flagged) ? ['workflow_email_paused'] : [],
            emails_sent: perMessage * sending.length,
            hard_bounce_rate: 0,
            complaint_rate: 0,
            failure_rate: 0,
            max_bounce_rate: 0.05,
            max_complaint_rate: 0.001,
            email_sending_paused: false,
            sending_allowance: null,
        },
        highlights: { top_volume: null, top_click_rate: null, top_conversions: null, watch_out: null },
        tab_counts: {
            all: sending.length,
            needs_attention: sending.filter((option) => option.flagged).length,
            live: sending.length - paused,
            scheduled: 0,
            paused,
            drafts: 0,
        },
        count: inTab.length,
        messages: inTab.slice(offset, offset + limit).map(({ workflow_id, name, paused, flagged: needsAttention }) => ({
            workflow_id,
            name,
            kind: 'workflow' as const,
            channels: ['email' as const],
            status: paused ? ('draft' as const) : ('active' as const),
            broadcast_state: null,
            is_code_send: false,
            code_email_id: null,
            template_id: null,
            email_sending_paused: needsAttention,
            paused,
            updated_at: labels[0],
            needs_attention: needsAttention,
            attention_reasons: needsAttention ? ['email_sending_paused' as const] : [],
            counts: { ...COUNTS, email_sent: perMessage },
            sent_delta_pct: null,
            sent_series: labels.map(() => SENT_PER_BUCKET),
            bounce_series: zeros,
            open_series: zeros,
            click_series: zeros,
        })),
        filter_options: options,
    }
}

describe('MessagingOverviewScene', () => {
    let options: MessagingFilterOptionApi[]
    let requests: Record<string, string>[]
    let setupRequests: number
    let releaseHeld: () => void
    let unmount: (() => void) | null
    let sendingStateWithheld: boolean
    let failuresLeft: number
    let integrationsFail: boolean
    let needsAttention: number
    let selectionResponse: Promise<void> | null

    function open(url: string, flags: string[] = [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]): void {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
        unmount = messagingOverviewLogic.mount()
        render(
            <Provider>
                <MessagingOverviewScene />
            </Provider>
        )
    }

    function element(dataAttr: string): HTMLElement {
        const found = document.querySelector<HTMLElement>(`[data-attr="${dataAttr}"]`)
        if (!found) {
            throw new Error(`No element with data-attr ${dataAttr}`)
        }
        return found
    }

    async function sentTotal(text: string): Promise<void> {
        await waitFor(() => expect(element('messaging-overview-sent-total')).toHaveTextContent(text))
    }

    function pickerOptionNow(name: string): HTMLElement {
        return within(element('messaging-overview-message-filter-options')).getByText(name)
    }

    function pickerOption(name: string): Promise<HTMLElement> {
        return waitFor(() => pickerOptionNow(name))
    }

    function rowNames(): string[] {
        return [
            ...element('messaging-overview-table').querySelectorAll('[data-attr="messaging-overview-message-name"]'),
        ].map((name) => name.textContent ?? '')
    }

    function shownRequests(): Record<string, string>[] {
        return requests.map(({ date_from, workflow_ids }) => ({ date_from, ...(workflow_ids ? { workflow_ids } : {}) }))
    }

    beforeEach(() => {
        options = optionsFor([FLOW_1, FLOW_2])
        requests = []
        setupRequests = 0
        unmount = null
        sendingStateWithheld = false
        failuresLeft = 0
        integrationsFail = false
        needsAttention = 0
        selectionResponse = null
        const held = new Promise<void>((resolve) => {
            releaseHeld = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': async ({ request }) => {
                    const params = Object.fromEntries(new URL(request.url).searchParams)
                    requests.push(params)
                    if (params.date_from === '24h') {
                        await held
                        return [500, { detail: 'Server error' }]
                    }
                    if (selectionResponse && params.workflow_ids) {
                        await selectionResponse
                    }
                    if (failuresLeft > 0) {
                        failuresLeft -= 1
                        return [500, { detail: 'Server error' }]
                    }
                    const flagged = new Set(options.slice(0, needsAttention).map((option) => option.workflow_id))
                    const overview = overviewFor(
                        params.date_from,
                        options,
                        params.workflow_ids?.split(',') ?? [],
                        params.tab,
                        Number(params.offset),
                        Number(params.limit),
                        flagged
                    )
                    if (sendingStateWithheld) {
                        overview.health.email_sending_paused = null
                    }
                    const [top] = overviewFor(
                        params.date_from,
                        options,
                        params.workflow_ids?.split(',') ?? [],
                        'all',
                        0,
                        options.length,
                        flagged
                    ).messages.sort(
                        (a, b) =>
                            b.counts.email_sent - a.counts.email_sent || b.workflow_id.localeCompare(a.workflow_id)
                    )
                    overview.highlights.top_volume = top
                        ? {
                              workflow_id: top.workflow_id,
                              name: top.name,
                              kind: 'workflow',
                              value: top.counts.email_sent,
                          }
                        : null
                    return [200, overview]
                },
                '/api/projects/:team_id/integrations/': () =>
                    integrationsFail
                        ? [500, { detail: 'Server error' }]
                        : [200, { count: INTEGRATIONS.length, next: null, previous: null, results: INTEGRATIONS }],
                '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) =>
                    params.id === '11' ? [200, MAIL_DOMAIN_STATUS] : [500, { detail: 'Server error' }],
                '/api/projects/:team_id/workflow_setup/status/': () => {
                    setupRequests += 1
                    return [
                        200,
                        {
                            steps: SETUP_STEPS.map(([key, title, path]) => ({
                                key,
                                done: key === 'channel',
                                title,
                                next_step: `Next: ${title}.`,
                                app_url: `https://app.example.com/project/${MOCK_TEAM_ID}${path}`,
                            })),
                            ready_to_send_email: false,
                            email_sending_paused: false,
                            next_open_step: 'domain',
                        },
                    ]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        jest.useRealTimers()
        cleanup()
        unmount?.()
    })

    it.each([
        ['the defaults', '/messaging', { date_from: '7d', tab: 'all', limit: '25', offset: '0' }],
        [
            'every param in the URL',
            `/messaging?date_from=30d&messages=${FLOW_1},${FLOW_2}&tab=live&page=3`,
            { date_from: '30d', tab: 'live', limit: '25', offset: '50', workflow_ids: `${FLOW_1},${FLOW_2}` },
        ],
        [
            'unknown values, which fall back to the defaults',
            '/messaging?date_from=1y&tab=archived&page=1.04',
            { date_from: '7d', tab: 'all', limit: '25', offset: '0' },
        ],
        [
            'only well-formed message ids, once each, and a page the endpoint accepts',
            `/messaging?messages=cut-off-id,%20${FLOW_1.toUpperCase()},${FLOW_1}%20,${FLOW_2.replaceAll('-', '')}&page=1e300`,
            { date_from: '7d', tab: 'all', limit: '25', offset: '0', workflow_ids: `${FLOW_1},${FLOW_2}` },
        ],
        [
            'every message when the URL names more than the endpoint takes',
            `/messaging?messages=${Array.from({ length: 201 }, (_, i) => flow(i)).join(',')}`,
            { date_from: '7d', tab: 'all', limit: '25', offset: '0' },
        ],
    ])('requests %s once on open', async (_, url, request) => {
        open(url)

        await sentTotal(String(RANGES[request.date_from].buckets * SENT_PER_BUCKET * 2))
        expect(requests).toEqual([request])
    })

    it('dims the chart while a burst of picker clicks settles, then sends one request for the last selection', async () => {
        open('/messaging?page=2')
        await sentTotal('42')
        fireEvent.click(element('messaging-overview-message-filter'))
        await pickerOption('Message 1')

        jest.useFakeTimers()
        for (const name of ['Message 1', 'Message 1', 'Message 2']) {
            fireEvent.click(pickerOptionNow(name))
            act(() => {
                jest.advanceTimersByTime(100)
            })
        }
        expect(element('messaging-overview-results')).toHaveClass('opacity-50')
        expect(element('messaging-overview-message-filter')).toHaveTextContent('Messages: 1 of 2')
        act(() => {
            jest.advanceTimersByTime(300)
        })
        jest.useRealTimers()

        await sentTotal('21')
        expect(element('messaging-overview-results')).not.toHaveClass('opacity-50')
        expect(shownRequests()).toEqual([{ date_from: '7d' }, { date_from: '7d', workflow_ids: FLOW_1 }])
        expect(requests.at(-1)?.offset).toEqual('0')
        expect(router.values.searchParams).toEqual({ messages: FLOW_1 })
        expect(rowNames()).toEqual(['Message 1'])
    })

    it('sends one request when the range changes while a picker click waits', async () => {
        open('/messaging')
        await sentTotal('42')
        fireEvent.click(element('messaging-overview-message-filter'))

        jest.useFakeTimers()
        fireEvent.click(await pickerOption('Message 2'))
        fireEvent.click(element('messaging-overview-date-range-30d'))
        act(() => {
            jest.advanceTimersByTime(1000)
        })
        jest.useRealTimers()

        await sentTotal('90')
        expect(shownRequests()).toEqual([{ date_from: '7d' }, { date_from: '30d', workflow_ids: FLOW_1 }])
    })

    it('refuses a picker click that would select more messages than the endpoint takes, short of all of them', async () => {
        options = optionsFor(Array.from({ length: 202 }, (_, i) => flow(i)))
        const saved = options.slice(0, 200).map((option) => option.workflow_id)
        open(`/messaging?messages=${saved.join(',')}`)
        await sentTotal('4,200')

        fireEvent.click(element('messaging-overview-message-filter'))
        fireEvent.change(await screen.findByPlaceholderText('Search messages'), { target: { value: 'Message 201' } })
        fireEvent.click(await pickerOption('Message 201'))

        expect(element('messaging-overview-results')).not.toHaveClass('opacity-50')
        expect(element('messaging-overview-message-filter')).toHaveTextContent('Messages: 200 of 202')
        expect(requests).toHaveLength(1)
        expect(router.values.searchParams).toEqual({ messages: saved.join(',') })
    })

    it('keeps the newer range on screen when the request it replaced fails late', async () => {
        open('/messaging')
        await sentTotal('42')

        fireEvent.click(element('messaging-overview-date-range-24h'))
        fireEvent.click(element('messaging-overview-date-range-30d'))
        await sentTotal('180')
        releaseHeld()
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()

        expect(shownRequests().map((request) => request.date_from)).toEqual(['7d', '24h', '30d'])
        expect(element('messaging-overview-sent-total')).toHaveTextContent('180')
        expect(screen.queryByText(/Couldn't load your messages/)).not.toBeInTheDocument()
    })

    it('shows the error when the current request fails, and the chart again after Try again', async () => {
        failuresLeft = 1
        open('/messaging')

        expect(await screen.findByText(/Couldn't load your messages/)).toBeInTheDocument()
        expect(document.querySelector('[data-attr="messaging-overview-sent-total"]')).toBeNull()
        fireEvent.click(element('messaging-overview-retry'))

        await sentTotal('42')
        expect(screen.queryByText(/Couldn't load your messages/)).not.toBeInTheDocument()
    })

    it.each([
        ['an editor the setup steps', AccessControlLevel.Editor, false, 'Set up a channel to send from', 1, true],
        [
            'a viewer an empty state without asking for setup',
            AccessControlLevel.Viewer,
            false,
            'No messages to show',
            0,
            false,
        ],
        [
            'an editor denied some workflows an empty state without asking for setup',
            AccessControlLevel.Editor,
            true,
            'No messages to show',
            0,
            false,
        ],
    ])(
        'shows a project with no messages to %s',
        async (_, level, withheld, heading, expectedSetupRequests, showsNextStep) => {
            const priorAppContext = window.POSTHOG_APP_CONTEXT
            window.POSTHOG_APP_CONTEXT = {
                ...priorAppContext,
                resource_access_control: {
                    ...priorAppContext?.resource_access_control,
                    [AccessControlResourceType.Workflow]: level,
                },
            } as AppContext
            try {
                options = []
                sendingStateWithheld = withheld
                open('/messaging')

                expect(await screen.findByText(heading)).toBeInTheDocument()
                await expectLogic(messagingOverviewLogic).toFinishAllListeners()
                expect(setupRequests).toEqual(expectedSetupRequests)
                expect(
                    [...document.querySelectorAll('[data-attr="messaging-overview-onboarding-next-step"]')].map(
                        (link) => link.getAttribute('href')
                    )
                ).toEqual(
                    showsNextStep ? [`/project/${MOCK_TEAM_ID}/workflows/onboarding?path=messaging&step=domain`] : []
                )
            } finally {
                window.POSTHOG_APP_CONTEXT = priorAppContext
            }
        }
    )

    it('pages through the table and resets to the first page on a tab change', async () => {
        options = optionsFor(Array.from({ length: 30 }, (_, index) => flow(index + 1)))
        open('/messaging')
        await waitFor(() => expect(rowNames()).toHaveLength(25))
        const history = getPluginContext('router').history as { index: number }
        const indexBefore = history.index

        fireEvent.click(document.querySelector('[aria-label="Next page"]') as HTMLElement)
        await waitFor(() =>
            expect(rowNames()).toEqual(['Message 5', 'Message 6', 'Message 7', 'Message 8', 'Message 9'])
        )
        expect(router.values.searchParams).toEqual({ page: 2 })
        expect(requests.map(({ tab, offset }) => [tab, offset])).toEqual([
            ['all', '0'],
            ['all', '25'],
        ])

        fireEvent.click(document.querySelector('[aria-label="Previous page"]') as HTMLElement)
        await waitFor(() => expect(router.values.searchParams).toEqual({}))
        expect(history.index - indexBefore).toBe(2)

        fireEvent.click(document.querySelector('[aria-label="Next page"]') as HTMLElement)
        await waitFor(() => expect(router.values.searchParams).toEqual({ page: 2 }))

        fireEvent.click(screen.getByText('Paused 3'))
        await waitFor(() => expect(rowNames()).toEqual(['Message 10', 'Message 20', 'Message 30']))
        expect(
            [...element('messaging-overview-table').querySelectorAll('tbody tr')].map((row) =>
                row.textContent?.includes('Paused')
            )
        ).toEqual([true, true, true])
        expect(router.values.searchParams).toEqual({ tab: 'paused' })
        expect(requests.slice(-1).map(({ tab, offset }) => [tab, offset])).toEqual([['paused', '0']])
    })

    it('flips the health card to the channels and back', async () => {
        open('/messaging')
        await sentTotal('42')

        fireEvent.click(element('messaging-overview-view-channels'))
        const channels = await waitFor(() => element('messaging-overview-channels'))
        await waitFor(() => expect(channels).toHaveTextContent('DMARC pending'))
        expect(channels).toHaveTextContent('mail.example.com')
        expect(channels).toHaveTextContent('SPF verified')
        expect(channels).toHaveTextContent('DKIM verified')
        expect(channels).toHaveTextContent('news.example.com')
        expect(channels).toHaveTextContent("Couldn't check the DNS records.")
        expect(channels).toHaveTextContent('Apple Push Notifications')

        fireEvent.click(element('messaging-overview-back-to-health'))
        expect(element('messaging-overview-health-card')).toHaveTextContent('Messaging health')
        expect(document.querySelector('[data-attr="messaging-overview-channels"]')).toBeNull()
    })

    it.each([
        [0, 'All clear', 'No message needs attention'],
        [2, '2', 'See the Needs attention tab'],
    ])('the watch-out card, with %s messages that need attention, reads %s', async (count, value, guidance) => {
        needsAttention = count
        open('/messaging')
        await sentTotal('42')

        const card = element('messaging-overview-spotlight-card-watch-out')
        expect([card.querySelector('.text-xl')?.textContent, card.textContent?.includes(guidance)]).toEqual([
            value,
            true,
        ])
        fireEvent.click(screen.getByText(`Needs attention ${count}`))
        await waitFor(() => expect(requests.at(-1)?.tab).toEqual('needs_attention'))
        await waitFor(() => expect(rowNames()).toHaveLength(count))
    })

    it('names a spotlight message from another page and tab without an action to open it', async () => {
        options = optionsFor(Array.from({ length: 30 }, (_, index) => flow(index + 1)))
        open('/messaging?date_from=30d&tab=live&page=2')
        const card = (): HTMLElement => element('messaging-overview-spotlight-card-top-volume')
        await waitFor(() => expect(card()).toHaveTextContent('Message 30'))

        expect([
            rowNames().includes('Message 30'),
            card().querySelectorAll('a, button, [role="button"]').length,
        ]).toEqual([false, 0])
    })

    it('keeps a spotlight message from opening until a picker selection loads', async () => {
        let releaseSelection = (): void => {}
        selectionResponse = new Promise<void>((resolve) => {
            releaseSelection = resolve
        })
        open('/messaging')
        await sentTotal('42')
        const openTop = (): HTMLElement => element('messaging-overview-spotlight-top-volume')
        const beforeClick = openTop().getAttribute('aria-disabled')
        fireEvent.click(element('messaging-overview-message-filter'))
        await pickerOption('Message 2')

        jest.useFakeTimers()
        fireEvent.click(pickerOptionNow('Message 2'))
        const whilePending = openTop().getAttribute('aria-disabled')
        act(() => {
            jest.advanceTimersByTime(300)
        })
        jest.useRealTimers()
        await waitFor(() => expect(requests.at(-1)?.workflow_ids).toEqual(FLOW_1))
        const whileLoading = openTop().getAttribute('aria-disabled')
        releaseSelection()

        await waitFor(() => expect(openTop().getAttribute('aria-disabled')).toEqual('false'))
        expect([beforeClick, whilePending, whileLoading]).toEqual(['false', 'true', 'true'])
    })

    it('says the channels could not load instead of showing none', async () => {
        integrationsFail = true
        open('/messaging')
        await sentTotal('42')

        fireEvent.click(element('messaging-overview-view-channels'))

        await waitFor(() =>
            expect(element('messaging-overview-channels')).toHaveTextContent("Couldn't load your channels.")
        )
        expect(element('messaging-overview-channels')).not.toHaveTextContent('No email domain yet')
    })

    it.each([
        [
            'leads the Automate pane and its saved place with its flag on',
            { [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]: true },
            'messaging',
        ],
        ['stays out of the Automate pane and its saved place with its flag off', {}, 'workflows'],
    ])('%s', (_, flags, firstKey) => {
        const shown = paneProducts(AUTOMATE_PANE).lead.filter((product) => isPaneProductShown(product, flags))

        expect(shown[0]?.key).toEqual(firstKey)
        expect(shown.some((product) => product.href === '/messaging')).toBe(firstKey === 'messaging')
        expect(placeLinkAvailable('/messaging', flags)).toBe(firstKey === 'messaging')
    })

    it('sends a person without the flag to workflows and never requests the overview', async () => {
        open('/messaging?tab=live', [])

        await waitFor(() => expect(router.values.location.pathname).toMatch(/\/workflows$/))
        expect(requests).toEqual([])
    })
})
