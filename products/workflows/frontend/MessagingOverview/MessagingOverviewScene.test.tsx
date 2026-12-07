import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider, useActions, useMountedLogic } from 'kea'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    MessagingCountsApi,
    MessagingMessageApi,
    MessagingOverviewApi,
} from 'products/workflows/frontend/generated/api.schemas'

import {
    AUDIENCE_PREFILL_PARAM,
    NAME_PREFILL_PARAM,
    SOURCE_PREFILL_PARAM,
    SOURCE_RECORD_PREFILL_PARAM,
} from '../Broadcasts/broadcastAudiencePrefill'
import { ATTEMPT_PREFILL_PARAM } from '../MessageAudience/messageAudienceAttempts'
import { EMAIL_PREFILL_PARAM } from '../MessageAudience/messageDrafts'
import { codeEmailLogic } from '../Transactional/code/codeEmailLogic'
import { MESSAGE_TEMPLATE_PREFILL_PARAM } from '../Workflows/emailTemplateWorkflowPrefill'
import type { WorkflowTab } from '../Workflows/workflowSceneLogic'
import { workflowSceneLogic } from '../Workflows/workflowSceneLogic'
import { TRIGGER_PREFILL_PARAM } from '../Workflows/workflowTriggerPrefill'
import { HUB_URL_KEYS } from './hubUrl'
import { messagingOverviewLogic } from './messagingOverviewLogic'
import { MessagingOverviewScene } from './MessagingOverviewScene'

jest.mock('posthog-js')

// The drawer's embedded scenes are whole pages. These stand-ins keep their real logics and the props the drawer passes.
jest.mock('../Workflows/WorkflowScene', () => ({
    WorkflowScene: ({
        id,
        tab,
        onTabChange,
    }: {
        id: string
        tab: WorkflowTab
        onTabChange?: (tab: WorkflowTab) => void
    }) => {
        useMountedLogic(workflowSceneLogic({ id, tab }))
        return (
            <button type="button" onClick={() => onTabChange?.('metrics')}>
                Workflow metrics tab
            </button>
        )
    },
}))
jest.mock('../Transactional/code/CodeEmailScene', () => ({
    CodeEmailScene: () => {
        const { setTab } = useActions(codeEmailLogic)
        return (
            <button type="button" onClick={() => setTab('sends')}>
                Code email sends tab
            </button>
        )
    },
}))
jest.mock('../Broadcasts/BroadcastScene', () => ({ BroadcastScene: () => <p>Broadcast</p> }))

const WORKFLOW_ID = '0193a1b2-0000-7000-8000-000000000001'
const CODE_EMAIL_ID = '0193a1b2-0000-7000-8000-000000000002'
const CODE_WORKFLOW_ID = '0193a1b2-0000-7000-8000-000000000003'

const COUNTS: MessagingCountsApi = {
    email_sent: 120,
    email_untracked: 0,
    email_delivered: 118,
    email_opened: 40,
    email_clicked: 12,
    email_bounced: 2,
    email_bounced_hard: 1,
    email_complained: 0,
    email_failed: 0,
    push_sent: 0,
    push_skipped: 0,
    push_failed: 0,
    push_opened: 0,
    workflow_conversions: 0,
}

function message(overrides: Partial<MessagingMessageApi>): MessagingMessageApi {
    return {
        workflow_id: WORKFLOW_ID,
        name: 'Welcome series',
        kind: 'workflow',
        channels: ['email'],
        status: 'active',
        broadcast_state: null,
        is_code_send: false,
        code_email_id: null,
        template_id: null,
        email_sending_paused: false,
        paused: false,
        updated_at: '2026-12-01T09:00:00Z',
        needs_attention: false,
        attention_reasons: [],
        counts: COUNTS,
        sent_delta_pct: null,
        created_by: null,
        tags: [],
        sent_series: null,
        bounce_series: null,
        open_series: null,
        click_series: null,
        ...overrides,
    }
}

const MESSAGES = [
    message({}),
    message({
        workflow_id: CODE_WORKFLOW_ID,
        name: 'Password reset',
        kind: 'transactional',
        is_code_send: true,
        code_email_id: CODE_EMAIL_ID,
    }),
]

function overview(): MessagingOverviewApi {
    const labels = ['2026-11-29T00:00:00Z', '2026-11-30T00:00:00Z']
    return {
        date_from: labels[0],
        date_to: '2026-12-01T00:00:00Z',
        interval: 'day',
        totals: { ...COUNTS, email_sent: 240 },
        previous_totals: null,
        sent_delta_pct: null,
        series: {
            labels,
            sent: [120, 120],
            delivered: [118, 118],
            opened: [40, 40],
            clicked: [12, 12],
            workflow_conversions: [0, 0],
        },
        health: {
            status: 'healthy',
            status_reasons: [],
            emails_sent: 240,
            hard_bounce_rate: 0,
            complaint_rate: 0,
            failure_rate: 0,
            max_bounce_rate: 0.05,
            max_complaint_rate: 0.001,
            email_sending_paused: false,
            sending_allowance: null,
        },
        highlights: { top_volume: null, top_click_rate: null, top_conversions: null, watch_out: null },
        tab_counts: { all: 2, needs_attention: 0, live: 2, scheduled: 0, paused: 0, drafts: 0 },
        count: MESSAGES.length,
        messages: MESSAGES,
        attention: [],
        filter_options: MESSAGES.map(({ workflow_id, name, kind, channels }) => ({
            workflow_id,
            name,
            kind,
            channels,
        })),
        available_tags: [],
        available_owners: [],
    }
}

type Reply = [number, unknown]

describe('MessagingOverviewScene', () => {
    let overviewRequests: URLSearchParams[]
    let activityRequests: URLSearchParams[]
    let otherHubRequests: string[]
    let activityReply: Reply
    let impactReply: Reply
    let recordingsReply: Reply

    function open(url: string, flags: string[] = [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]): void {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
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

    function pathname(): string {
        return removeProjectIdIfPresent(router.values.location.pathname)
    }

    function arrivals(): unknown[] {
        return jest
            .mocked(posthog.capture)
            .mock.calls.filter(([event]) => event === 'messaging surface viewed')
            .map(([, properties]) => properties)
    }

    beforeEach(() => {
        overviewRequests = []
        activityRequests = []
        otherHubRequests = []
        activityReply = [200, { results: [], has_more: false }]
        impactReply = [200, { sessions: [], has_more: false, link_tagging_enabled: true }]
        recordingsReply = [200, { results: {} }]
        jest.mocked(posthog.capture).mockClear()
        const other = (name: string, reply: () => Reply) => (): Reply => {
            otherHubRequests.push(name)
            return reply()
        }
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': ({ request }) => {
                    overviewRequests.push(new URL(request.url).searchParams)
                    return [200, overview()]
                },
                '/api/projects/:team_id/transactional_email_log/': ({ request }) => {
                    activityRequests.push(new URL(request.url).searchParams)
                    return activityReply
                },
                '/api/projects/:team_id/transactional_email_log/impact_sessions/': other(
                    'impact_sessions',
                    () => impactReply
                ),
                '/api/projects/:team_id/hog_flows/send_calendar/': other('send_calendar', () => [200, []]),
                '/api/projects/:team_id/hog_flows/reputation': other('reputation', () => [
                    200,
                    { workflows: [], isps: [] },
                ]),
            },
            post: {
                '/api/environments/:team_id/session_recordings/batch_check_exists': () => recordingsReply,
                '/api/projects/:team_id/session_recordings/batch_check_exists': () => recordingsReply,
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('sends a person without the flag to Workflows and asks the messaging endpoints for nothing', async () => {
        open('/messaging?section=messages', [])

        await waitFor(() => expect(pathname()).toEqual('/workflows'))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect([overviewRequests, activityRequests, otherHubRequests]).toEqual([[], [], []])
    })

    it('lays the hub out as nine section tabs with no jump menu', async () => {
        open('/messaging')

        await waitFor(() => element('messaging-hub-overview'))
        expect(
            [...element('messaging-hub-tabs').querySelectorAll('[data-attr^="messaging-hub-tab-"]')].map(
                (tab) => tab.textContent
            )
        ).toEqual([
            'Overview',
            'Messages',
            'Activity',
            'Audience',
            'Calendar',
            'Templates',
            'Health',
            'Channels',
            'Settings',
        ])
        expect(screen.queryByText(/Jump to/)).not.toBeInTheDocument()
    })

    it('counts one overview arrival while the person moves between sections', async () => {
        open('/messaging')
        await waitFor(() => element('messaging-hub-overview'))

        for (const section of ['messages', 'activity', 'overview']) {
            fireEvent.click(element(`messaging-hub-tab-${section}`))
        }

        await waitFor(() => expect(router.values.searchParams).toEqual({}))
        expect(arrivals()).toEqual([{ surface: 'overview', via: 'home', flag_enabled: true }])
    })

    it('sends the search bar filters to the server, from the URL and from a typed chip', async () => {
        open('/messaging?section=messages&mq=type%3Aworkflow%20-channel%3Apush')
        await waitFor(() => element('messaging-hub-messages-table'))

        fireEvent.change(element('messaging-hub-messages-search-input'), { target: { value: 'status:paused ' } })

        await waitFor(() =>
            expect(overviewRequests.map((request) => request.getAll('filter'))).toEqual([
                ['type:workflow', '-channel:push'],
                ['type:workflow', '-channel:push', 'status:paused'],
            ])
        )
        expect(router.values.searchParams.mq).toEqual('type:workflow -channel:push status:paused')
    })

    it('scopes Activity to transactional sends and offers no way to exclude', async () => {
        open('/messaging?section=activity')

        await waitFor(() =>
            expect(element('messaging-hub-activity')).toHaveTextContent(
                'Transactional email sends from the last 30 days. For workflow and broadcast sends, open any message to view its logs.'
            )
        )
        const input = element('messaging-hub-activity-search-input')
        const suggestions = (): Element | null =>
            document.querySelector('[data-attr="messaging-hub-activity-search-suggestions"]')
        fireEvent.focus(input)
        fireEvent.change(input, { target: { value: 'st' } })
        const offeredForPrefix = await waitFor(() => within(suggestions() as HTMLElement).getAllByRole('option').length)
        fireEvent.change(input, { target: { value: '-' } })

        await waitFor(() => expect(suggestions()).toBeNull())
        expect([offeredForPrefix, activityRequests.map((request) => request.get('workflow_id'))]).toEqual([1, [null]])
    })

    it('tells a person without access to people why Activity is empty', async () => {
        activityReply = [403, { detail: 'You do not have permission to perform this action.' }]
        open('/messaging?section=activity')

        await waitFor(() =>
            expect(element('messaging-hub-activity-forbidden')).toHaveTextContent(
                'You need access to people to see who was emailed'
            )
        )
        expect(document.querySelector('[data-attr="messaging-hub-activity-table"]')).toBeNull()
    })

    it.each<[string, Reply, Reply, string]>([
        [
            'link tagging is off',
            [200, { sessions: [], has_more: false, link_tagging_enabled: false }],
            [200, { results: {} }],
            "Link tagging is off, so a click can't be tied to the session it started.",
        ],
        [
            'no session followed a click',
            [200, { sessions: [], has_more: false, link_tagging_enabled: true }],
            [200, { results: {} }],
            'No post-click sessions in this range.',
        ],
        [
            'the person cannot query project data',
            [403, { detail: 'You do not have permission to perform this action.' }],
            [200, { results: {} }],
            "You need access to query this project's data to see the sessions after a click.",
        ],
        [
            'a session after a click has a recording',
            [
                200,
                {
                    sessions: [
                        {
                            session_id: 'session-1',
                            message_id: 'message-1',
                            workflow_id: WORKFLOW_ID,
                            first_pageview_at: '2026-11-30T10:00:00Z',
                        },
                    ],
                    has_more: false,
                    link_tagging_enabled: true,
                },
            ],
            [200, { results: { 'session-1': true } }],
            'Welcome series',
        ],
    ])('shows the after-the-click card when %s', async (_, impact, recordings, text) => {
        impactReply = impact
        recordingsReply = recordings
        open('/messaging')

        await waitFor(() => expect(element('messaging-hub-post-click')).toHaveTextContent(text))
        expect(document.querySelectorAll('[data-attr="messaging-hub-post-click-replay"]')).toHaveLength(
            text === 'Welcome series' ? 1 : 0
        )
    })

    it.each<[string, string, string, () => unknown]>([
        [
            'a workflow',
            'Welcome series',
            'Workflow metrics tab',
            () => workflowSceneLogic({ id: WORKFLOW_ID, tab: 'workflow' }).values.currentTab,
        ],
        ['an email sent from code', 'Password reset', 'Code email sends tab', () => router.values.searchParams.tab],
    ])(
        'opens %s in the drawer, keeps its inner tabs on the hub, and restores the hub URL on close',
        async (_, name, innerTab, shownTab) => {
            open('/messaging?section=messages&range=30d')
            fireEvent.click(await screen.findByText(name))
            const peek = router.values.searchParams.peek

            fireEvent.click(await screen.findByText(innerTab))
            const whileOpen = { pathname: pathname(), peek: router.values.searchParams.peek, tab: shownTab() }
            fireEvent.click(element('messaging-hub-drawer-close'))

            await waitFor(() => expect(router.values.searchParams).toEqual({ section: 'messages', range: '30d' }))
            expect([peek, whileOpen, pathname()]).toEqual([
                name === 'Welcome series' ? `workflow:${WORKFLOW_ID}` : `code:${CODE_EMAIL_ID}`,
                { pathname: '/messaging', peek, tab: name === 'Welcome series' ? 'metrics' : 'sends' },
                '/messaging',
            ])
        }
    )

    it('owns no URL key that a scene in the drawer reads', () => {
        const embeddedSceneKeys = [
            'tab',
            'step',
            'action',
            TRIGGER_PREFILL_PARAM,
            MESSAGE_TEMPLATE_PREFILL_PARAM,
            EMAIL_PREFILL_PARAM,
            ATTEMPT_PREFILL_PARAM,
            AUDIENCE_PREFILL_PARAM,
            NAME_PREFILL_PARAM,
            SOURCE_PREFILL_PARAM,
            SOURCE_RECORD_PREFILL_PARAM,
        ]

        expect(HUB_URL_KEYS.filter((key) => embeddedSceneKeys.includes(key))).toEqual([])
    })
})
