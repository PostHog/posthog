import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { MessagingCountsApi, MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { messagingOverviewLogic, selectionLimitReason } from './messagingOverviewLogic'

const FLOW_1 = '0193a1b2-0000-7000-8000-000000000001'
const FLOW_2 = '0193a1b2-0000-7000-8000-000000000002'
const ARCHIVED_FLOW = '0193a1b2-0000-7000-8000-000000000003'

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

function overviewFor(dateFrom: string): MessagingOverviewApi {
    return {
        date_from: dateFrom,
        date_to: '2026-12-05T00:00:00Z',
        interval: 'day',
        totals: COUNTS,
        previous_totals: COUNTS,
        sent_delta_pct: null,
        series: { labels: [], sent: [], delivered: [], opened: [], clicked: [], workflow_conversions: [] },
        health: {
            status: 'healthy',
            status_reasons: [],
            emails_sent: 0,
            hard_bounce_rate: null,
            complaint_rate: null,
            failure_rate: null,
            max_bounce_rate: 0.05,
            max_complaint_rate: 0.001,
            email_sending_paused: false,
            sending_allowance: null,
        },
        highlights: { top_volume: null, top_click_rate: null, top_conversions: null, watch_out: null },
        tab_counts: {},
        count: 0,
        messages: [],
        filter_options: [FLOW_1, FLOW_2].map((workflow_id) => ({
            workflow_id,
            name: workflow_id,
            kind: 'workflow' as const,
            channels: ['email' as const],
        })),
    }
}

describe('messagingOverviewLogic', () => {
    let logic: ReturnType<typeof messagingOverviewLogic.build>
    let requests: Record<string, string>[]
    let releaseFailure: () => void

    async function open(url: string, flags: string[]): Promise<void> {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
        logic = messagingOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        requests = []
        const failureGate = new Promise<void>((resolve) => {
            releaseFailure = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': async ({ request }) => {
                    const params = Object.fromEntries(new URL(request.url).searchParams)
                    requests.push(params)
                    if (params.date_from === '24h') {
                        await failureGate
                        return [500, { detail: 'Server error' }]
                    }
                    return [200, overviewFor(params.date_from)]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => logic.unmount())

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
            `/messaging?messages=${FLOW_1},cut-off-id,${FLOW_1}&page=1e300`,
            { date_from: '7d', tab: 'all', limit: '25', offset: '0', workflow_ids: FLOW_1 },
        ],
        [
            'every message when the URL names more than the endpoint takes',
            `/messaging?messages=${Array.from({ length: 201 }, (_, i) => `0193a1b2-0000-7000-8000-${String(i).padStart(12, '0')}`).join(',')}`,
            { date_from: '7d', tab: 'all', limit: '25', offset: '0' },
        ],
    ])('requests %s once on open', async (_, url, request) => {
        await open(url, [FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        expect(requests).toEqual([request])
        expect(logic.values.overview?.date_from).toEqual(request.date_from)
    })

    it('starts a changed filter from the first page, sends one request for a burst of selections, and writes it to the URL', async () => {
        await open('/messaging?page=2', [FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        logic.actions.setTab('needs_attention')
        await expectLogic(logic).toFinishAllListeners()
        jest.useFakeTimers()
        logic.actions.setWorkflowIds([FLOW_2])
        logic.actions.setWorkflowIds([FLOW_1])
        jest.advanceTimersByTime(300)
        jest.useRealTimers()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toHaveLength(3)
        expect(requests.at(-1)).toEqual({
            date_from: '7d',
            tab: 'needs_attention',
            limit: '25',
            offset: '0',
            workflow_ids: FLOW_1,
        })
        expect(router.values.searchParams).toEqual({ tab: 'needs_attention', messages: FLOW_1 })
    })

    it('ignores a failure from a request that a newer range replaced', async () => {
        await open('/messaging', [FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        logic.actions.setDateRange('24h')
        logic.actions.setDateRange('30d')
        await expectLogic(logic).toDispatchActions(['loadOverviewSuccess'])
        releaseFailure()
        await expectLogic(logic).toFinishAllListeners()

        expect(requests.map((request) => request.date_from)).toEqual(['7d', '24h', '30d'])
        expect(logic.values.overviewFailed).toBe(false)
        expect(logic.values.overview?.date_from).toEqual('30d')
    })

    it('drops a saved message that no longer exists from the filter and the URL', async () => {
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.EMAIL_MESSAGING_HOME], {
            [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]: true,
        })
        router.actions.push(`/messaging?messages=${ARCHIVED_FLOW}`)
        logic = messagingOverviewLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadOverviewSuccess', 'setWorkflowIds'])

        expect(requests).toEqual([
            { date_from: '7d', tab: 'all', limit: '25', offset: '0', workflow_ids: ARCHIVED_FLOW },
        ])
        expect(logic.values.params.workflowIds).toBeNull()
        expect(router.values.searchParams).toEqual({})
    })

    it.each([
        ['allows the endpoint maximum', 200, 210, null],
        ['refuses a selection past it', 209, 210, 'Select up to 200 messages, or all of them'],
        ['allows every message, which sends no ids', 210, 210, null],
    ])('selectionLimitReason %s', (_, selected, total, reason) => {
        expect(selectionLimitReason(selected, total)).toEqual(reason)
    })

    it('sends a person without the flag to workflows and never requests the overview', async () => {
        await open('/messaging?tab=live', [])

        expect(router.values.location.pathname).toMatch(/\/workflows$/)
        expect(requests).toEqual([])
    })
})
