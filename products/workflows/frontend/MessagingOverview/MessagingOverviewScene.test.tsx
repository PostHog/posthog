import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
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

function overviewFor(
    range: string,
    options: MessagingFilterOptionApi[],
    workflowIds: string[],
    offset: number,
    limit: number
): MessagingOverviewApi {
    const { buckets, interval, hours } = RANGES[range]
    const labels = Array.from({ length: buckets }, (_, i) =>
        new Date(END - (buckets - i) * hours * 3_600_000).toISOString()
    )
    const zeros = labels.map(() => 0)
    const sending = options.filter((option) => workflowIds.length === 0 || workflowIds.includes(option.workflow_id))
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
            status: 'healthy',
            status_reasons: [],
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
            needs_attention: 0,
            live: sending.length,
            scheduled: 0,
            paused: 0,
            drafts: 0,
        },
        count: sending.length,
        messages: sending.slice(offset, offset + limit).map(({ workflow_id, name }) => ({
            workflow_id,
            name,
            kind: 'workflow' as const,
            channels: ['email' as const],
            status: 'active' as const,
            broadcast_state: null,
            is_code_send: false,
            code_email_id: null,
            template_id: null,
            email_sending_paused: false,
            paused: false,
            updated_at: labels[0],
            needs_attention: false,
            attention_reasons: [],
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

    function shownRequests(): Record<string, string>[] {
        return requests.map(({ date_from, workflow_ids }) => ({ date_from, ...(workflow_ids ? { workflow_ids } : {}) }))
    }

    beforeEach(() => {
        options = optionsFor([FLOW_1, FLOW_2])
        requests = []
        setupRequests = 0
        unmount = null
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
                    return [
                        200,
                        overviewFor(
                            params.date_from,
                            options,
                            params.workflow_ids?.split(',') ?? [],
                            Number(params.offset),
                            Number(params.limit)
                        ),
                    ]
                },
                '/api/projects/:team_id/workflow_setup/status/': () => {
                    setupRequests += 1
                    return [
                        200,
                        {
                            steps: [
                                {
                                    key: 'channel',
                                    done: false,
                                    title: 'Connect a channel',
                                    next_step: 'Connect an email channel to send from.',
                                    app_url: '/workflows/channels',
                                },
                            ],
                            ready_to_send_email: false,
                            email_sending_paused: false,
                            next_open_step: 'channel',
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
        await screen.findByText('Message 1')

        jest.useFakeTimers()
        for (const name of ['Message 1', 'Message 1', 'Message 2']) {
            fireEvent.click(screen.getByText(name))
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
    })

    it('sends one request when the range changes while a picker click waits', async () => {
        open('/messaging')
        await sentTotal('42')
        fireEvent.click(element('messaging-overview-message-filter'))
        await screen.findByText('Message 2')

        jest.useFakeTimers()
        fireEvent.click(screen.getByText('Message 2'))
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
        fireEvent.click(await screen.findByText('Message 201'))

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

    it.each([
        ['an editor the setup steps', AccessControlLevel.Editor, 'Set up a channel to send from', 1, true],
        [
            'a viewer an empty state without asking for setup',
            AccessControlLevel.Viewer,
            'No messages to show',
            0,
            false,
        ],
    ])('shows a project with no messages to %s', async (_, level, heading, expectedSetupRequests, showsNextStep) => {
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
            open('/messaging')

            expect(await screen.findByText(heading)).toBeInTheDocument()
            await expectLogic(messagingOverviewLogic).toFinishAllListeners()
            expect(setupRequests).toEqual(expectedSetupRequests)
            expect(
                document.querySelector('[data-attr="messaging-overview-onboarding-next-step"]')?.getAttribute('href')
            ).toEqual(showsNextStep ? expect.stringMatching(/\/workflows\/channels$/) : undefined)
        } finally {
            window.POSTHOG_APP_CONTEXT = priorAppContext
        }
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
