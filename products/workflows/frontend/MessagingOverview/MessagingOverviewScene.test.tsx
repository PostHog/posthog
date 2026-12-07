import { MOCK_DEFAULT_TEAM, MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider, useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { expectLogic, testUtilsPlugin } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { organizationLogic } from 'scenes/organizationLogic'
import { projectLogic } from 'scenes/projectLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKea } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import type { CodeEmailApi } from 'products/messaging/frontend/generated/api.schemas'
import type {
    MessagingAttentionReasonEnumApi,
    MessagingCountsApi,
    MessagingMessageApi,
    MessagingOverviewApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { codeEmailLogic } from '../Transactional/code/codeEmailLogic'
import type { HogFlow } from '../Workflows/hogflows/types'
import { workflowsReputationLogic } from '../Workflows/Reputation/workflowsReputationLogic'
import { workflowLogic } from '../Workflows/workflowLogic'
import type { WorkflowTab } from '../Workflows/workflowSceneLogic'
import { workflowSceneLogic } from '../Workflows/workflowSceneLogic'
import { MAX_OFFSET } from './hubUrl'
import { messagingChannelsLogic } from './messagingChannelsLogic'
import { messagingOverviewLogic } from './messagingOverviewLogic'
import { MessagingOverviewScene } from './MessagingOverviewScene'
import { engagementLogic } from './sections/audience/engagementLogic'

jest.mock('posthog-js')

const { ToastContainer, toast } = jest.requireActual('react-toastify')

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
        const { currentTab } = useValues(workflowSceneLogic({ id, tab }))
        const { setWorkflowValue } = useActions(workflowLogic({ id }))
        return (
            <>
                <p>{`Workflow tab: ${currentTab}`}</p>
                <button type="button" onClick={() => onTabChange?.('metrics')}>
                    Workflow metrics tab
                </button>
                <button type="button" onClick={() => setWorkflowValue('name', 'Welcome series v2')}>
                    Rename workflow
                </button>
            </>
        )
    },
}))
jest.mock('../Transactional/code/CodeEmailScene', () => ({
    CodeEmailScene: () => {
        const { tab } = useValues(codeEmailLogic)
        const { setTab, updateCodeEmail } = useActions(codeEmailLogic)
        return (
            <>
                <p>{`Code email tab: ${tab}`}</p>
                <button type="button" onClick={() => setTab('sends')}>
                    Code email sends tab
                </button>
                <button
                    type="button"
                    onClick={() => updateCodeEmail({ description: 'Sent when someone resets a password' })}
                >
                    Rename code email
                </button>
            </>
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

const WORKFLOW = {
    id: WORKFLOW_ID,
    name: 'Welcome series',
    actions: [],
    edges: [],
    conversion: { filters: [] },
    exit_condition: 'exit_only_at_end',
    version: 1,
    status: 'active',
    team_id: MOCK_TEAM_ID,
    trigger: { type: 'event', filters: {} },
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-12-01T09:00:00Z',
    user_access_level: AccessControlLevel.Editor,
} as unknown as HogFlow

const CODE_EMAIL: CodeEmailApi = {
    id: CODE_EMAIL_ID,
    key: 'password-reset',
    hog_flow_id: CODE_WORKFLOW_ID,
    description: '',
    tags: [],
    sensitive: false,
    source_url: null,
    source_origin: null,
    created_at: '2026-11-01T00:00:00Z',
    user_access_level: 'editor',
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

function overview(overrides: Partial<MessagingOverviewApi> = {}): MessagingOverviewApi {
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
        ...overrides,
    }
}

type Reply = [number, unknown]

function healthWorkflow(id: string, name: string, paused: boolean): Record<string, unknown> {
    return {
        hog_flow_id: id,
        hog_flow_name: name,
        emails_sent: 100,
        bounce_rate: 0,
        complaint_rate: 0,
        email_sending_paused: paused,
        email_sending_paused_at: paused ? '2026-12-01T09:00:00Z' : null,
        email_sending_paused_reason: '',
    }
}

describe('MessagingOverviewScene', () => {
    let overviewRequests: URLSearchParams[]
    let overviewReply: () => Reply | Promise<Reply>
    let activityRequests: URLSearchParams[]
    let otherHubRequests: string[]
    let activityReply: Reply
    let impactReply: Reply
    let recordingsReply: Reply
    let reputationReply: (search: string) => Reply | Promise<Reply>
    let reputationSearches: string[]
    let statsReply: Reply
    let serverTags: Record<string, string[]>
    let tagSaves: { teamId: number; id: string; tags: string[]; release: () => void }[]
    let tagSaveFails: boolean
    const appContextBeforeTest = window.POSTHOG_APP_CONTEXT

    function open(url: string, flags: string[] = [FEATURE_FLAGS.EMAIL_MESSAGING_HOME]): void {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
        render(
            <Provider>
                <MessagingOverviewScene />
                <ToastContainer />
            </Provider>
        )
    }

    function messageRow(name: string): HTMLElement {
        return within(element('messaging-hub-messages-table')).getByText(name).closest('tr') as HTMLElement
    }

    function grantWorkflowEditing(): void {
        window.POSTHOG_APP_CONTEXT = {
            ...appContextBeforeTest,
            resource_access_control: {
                ...appContextBeforeTest?.resource_access_control,
                [AccessControlResourceType.Workflow]: AccessControlLevel.Editor,
            },
        } as AppContext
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

    /** Routes through the window's own history, so Back is the browser's Back and the router hears its popstate. */
    function withBrowserHistory(): void {
        initKea({ beforePlugins: [testUtilsPlugin], routerHistory: window.history, routerLocation: window.location })
        preflightLogic.mount()
        teamLogic.mount()
        projectLogic.mount()
        organizationLogic.mount()
    }

    async function saveViewAs(name: string): Promise<void> {
        fireEvent.click(element('messaging-hub-messages-view-save'))
        fireEvent.change(await screen.findByPlaceholderText('Name this view'), { target: { value: name } })
        fireEvent.click(screen.getByText('Submit'))
        fireEvent.click(await screen.findByText(name))
        await waitFor(() =>
            expect(
                document.querySelector('[aria-selected="true"] [data-attr="messaging-hub-messages-view-saved"]')
            ).toHaveTextContent(name)
        )
    }

    function healthFinding(findingType: string, impact: string): Reply {
        return [
            200,
            {
                workflows: [],
                isps: [],
                aws: {
                    health: 'warning',
                    sending_status: 'ENABLED',
                    findings: [{ finding_type: findingType, impact, description: '', last_updated_at: null }],
                },
            },
        ]
    }

    beforeEach(() => {
        overviewRequests = []
        overviewReply = () => [
            200,
            overview({ messages: MESSAGES.map((row) => ({ ...row, tags: serverTags[row.workflow_id] ?? [] })) }),
        ]
        activityRequests = []
        otherHubRequests = []
        activityReply = [200, { results: [], has_more: false }]
        impactReply = [200, { sessions: [], has_more: false, link_tagging_enabled: true }]
        recordingsReply = [200, { results: {} }]
        reputationReply = () => [200, { workflows: [], isps: [] }]
        reputationSearches = []
        statsReply = [200, { results: [] }]
        serverTags = {}
        tagSaves = []
        tagSaveFails = false
        window.localStorage.clear()
        const other = (name: string, reply: () => Reply) => (): Reply => {
            otherHubRequests.push(name)
            return reply()
        }
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': ({ request }) => {
                    overviewRequests.push(new URL(request.url).searchParams)
                    return overviewReply()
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
                '/api/projects/:team_id/hog_flows/reputation': ({ request }) => {
                    otherHubRequests.push('reputation')
                    reputationSearches.push(new URL(request.url).searchParams.get('search') ?? '')
                    return reputationReply(new URL(request.url).searchParams.get('search') ?? '')
                },
                '/api/projects/:team_id/transactional_email_log/stats/': () => statsReply,
                '/api/environments/:team_id/hog_flows/:id/': () => [200, WORKFLOW],
                '/api/projects/:team_id/transactional_code_emails/:id/': () => [200, CODE_EMAIL],
            },
            patch: {
                '/api/projects/:team_id/transactional_code_emails/:id/': async ({ request }) => [
                    200,
                    { ...CODE_EMAIL, ...((await request.json()) as Partial<CodeEmailApi>) },
                ],
                '/api/projects/:team_id/hog_flows/:id/': async ({ request, params }) => {
                    const id = String(params.id)
                    const { tags } = (await request.json()) as { tags: string[] }
                    await new Promise<void>((release) =>
                        tagSaves.push({ teamId: Number(params.team_id), id, tags, release })
                    )
                    if (tagSaveFails) {
                        return [500, { detail: 'Server error' }]
                    }
                    serverTags = { ...serverTags, [id]: tags }
                    return [200, { tags }]
                },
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
        toast.dismiss()
        window.POSTHOG_APP_CONTEXT = appContextBeforeTest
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

    it('loads the overview once while the person moves between sections', async () => {
        open('/messaging')
        await waitFor(() => element('messaging-hub-overview'))

        for (const section of ['messages', 'activity', 'overview']) {
            fireEvent.click(element(`messaging-hub-tab-${section}`))
        }

        await waitFor(() => expect(router.values.searchParams).toEqual({}))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect(overviewRequests).toHaveLength(1)
    })

    it('checks no email domain on Overview until the person opens the channels, then each domain once', async () => {
        const checks: { beforeReveal: string[]; afterReveal: string[] } = { beforeReveal: [], afterReveal: [] }
        let revealed = false
        let integrationsServed = 0
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': () => {
                    integrationsServed += 1
                    return [
                        200,
                        {
                            count: 2,
                            next: null,
                            previous: null,
                            results: ['mail0.example.com', 'mail1.example.com'].map((domain, index) => ({
                                id: index + 1,
                                kind: 'email',
                                config: { domain, email: `hello@${domain}`, name: 'Example' },
                                display_name: `hello@${domain}`,
                                errors: '',
                                created_at: '2026-11-02T09:00:00Z',
                                created_by: null,
                            })),
                        },
                    ]
                },
                '/api/projects/:team_id/integrations/:id/email/status/': ({ params }) => {
                    ;(revealed ? checks.afterReveal : checks.beforeReveal).push(String(params.id))
                    return [200, { status: 'pending', verified: false, checked_at: null, steps: [], records: [] }]
                },
            },
        })
        open('/messaging')
        await waitFor(() => element('messaging-hub-view-channels'))
        await waitFor(() => expect(integrationsServed).toBe(1))
        // A check that the loaded senders started early is asked from the listener that handles them.
        await expectLogic(integrationsLogic).toFinishAllListeners()
        await expectLogic(messagingChannelsLogic).toFinishAllListeners()
        await act(async () => {
            await Promise.resolve()
        })
        const beforeReveal = [...checks.beforeReveal]
        revealed = true

        fireEvent.click(element('messaging-hub-view-channels'))
        const sendersShownAtOnce = ['mail0.example.com', 'mail1.example.com'].map(
            (domain) => within(element('messaging-hub-channels')).queryByText(domain) !== null
        )

        await waitFor(() => expect(screen.queryAllByText(/isn't verified$/)).toHaveLength(2))
        expect([beforeReveal, sendersShownAtOnce, [...checks.beforeReveal, ...checks.afterReveal].sort()]).toEqual([
            [],
            [true, true],
            ['1', '2'],
        ])
        expect(checks.afterReveal.sort()).toEqual(['1', '2'])
    })

    it('shows an error, not the last overview, when a refresh for new filters fails', async () => {
        open('/messaging')
        await waitFor(() => element('messaging-hub-overview'))

        overviewReply = () => [500, { detail: 'Server error' }]
        fireEvent.click(element('messaging-hub-range-30d'))

        await waitFor(() => element('messaging-hub-load-error'))
        expect(document.querySelector('[data-attr="messaging-hub-overview"]')).toBeNull()
    })

    it("drops the last project's overview and asks again after a project switch", async () => {
        open('/messaging')
        await waitFor(() => element('messaging-hub-overview'))
        let release = (): void => {}
        overviewReply = () =>
            new Promise((resolve) => {
                release = () => resolve([200, overview()])
            })

        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_TEAM_ID + 1 })

        await waitFor(() => element('messaging-hub-loading'))
        expect([overviewRequests.length, document.querySelector('[data-attr="messaging-hub-overview"]')]).toEqual([
            2,
            null,
        ])
        release()
        await waitFor(() => element('messaging-hub-overview'))
    })

    it.each<[string, MessagingAttentionReasonEnumApi[], string[]]>([
        ['a rate the overview did not flag', [], []],
        ['a rate the overview flagged', ['bounce_rate_high'], ['Hard bounce rate at 3%']],
    ])('lists %s in the attention rail', async (_, reasons, titles) => {
        const base = overview()
        overviewReply = () => [
            200,
            overview({
                health: { ...base.health, hard_bounce_rate: 0.03, status_reasons: reasons },
                tab_counts: { ...base.tab_counts, needs_attention: 14 },
            }),
        ]
        open('/messaging')

        await waitFor(() => element('messaging-hub-alerts'))
        const alerts = element('messaging-hub-alerts')
        expect([
            [...alerts.querySelectorAll('[data-attr="messaging-hub-alert"] [title]')].map((title) =>
                title.getAttribute('title')
            ),
            within(alerts).queryByText(String(14 + titles.length)),
        ]).toEqual([titles, expect.anything()])
    })

    it('asks for no sends on a typed message filter that is not an id', async () => {
        open('/messaging?section=activity')
        expect(await screen.findByText('No transactional email sends in the last 30 days.')).toBeInTheDocument()

        fireEvent.change(element('messaging-hub-activity-search-input'), {
            target: { value: 'message:someone@example.com ' },
        })

        expect(await screen.findByText('No sends match these filters.')).toBeInTheDocument()
        expect([activityRequests, router.values.searchParams.aq]).toEqual([[expect.anything()], undefined])
    })

    it('searches Activity for typed words and keeps them out of the URL', async () => {
        open('/messaging?section=activity')
        await waitFor(() => expect(activityRequests).toHaveLength(1))
        const input = element('messaging-hub-activity-search-input')

        fireEvent.change(input, { target: { value: 'status:failed someone@example.com' } })
        fireEvent.keyDown(input, { key: 'Enter' })

        await waitFor(() => expect(activityRequests).toHaveLength(2))
        expect([
            activityRequests[1].get('search'),
            activityRequests[1].get('status'),
            router.values.searchParams.aq,
        ]).toEqual(['someone@example.com', 'failed', 'status:failed'])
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
            'only the newest clicked sends were read',
            [200, { sessions: [], has_more: true, link_tagging_enabled: true }],
            [200, { results: {} }],
            "Older clicked sends in this range weren't checked.",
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
    ])('shows the post-click replays card when %s', async (_, impact, recordings, text) => {
        impactReply = impact
        recordingsReply = recordings
        open('/messaging')

        await waitFor(() => expect(element('messaging-hub-post-click')).toHaveTextContent(text))
        expect(document.querySelectorAll('[data-attr="messaging-hub-post-click-replay"]')).toHaveLength(
            text === 'Welcome series' ? 1 : 0
        )
    })

    it.each<[string, string, string, string, string]>([
        ['a workflow', 'Welcome series', 'Workflow metrics tab', 'Workflow tab: metrics', 'Workflow'],
        [
            'an email sent from code',
            'Password reset',
            'Code email sends tab',
            'Code email tab: sends',
            'Email sent from code',
        ],
    ])(
        'opens %s in the drawer under its kind, keeps its inner tabs on the hub, and restores the hub URL on close',
        async (_, name, innerTab, shownTab, label) => {
            open('/messaging?section=messages&range=30d')
            fireEvent.click(await screen.findByText(name))
            const peek = router.values.searchParams.peek

            fireEvent.click(await screen.findByText(innerTab))
            await screen.findByText(shownTab)
            const whileOpen = {
                pathname: pathname(),
                peek: router.values.searchParams.peek,
                label: element('messaging-hub-drawer').closest('[role="dialog"]')?.getAttribute('aria-label'),
            }
            fireEvent.click(element('messaging-hub-drawer-close'))

            await waitFor(() => expect(router.values.searchParams).toEqual({ section: 'messages', range: '30d' }))
            expect([peek, whileOpen, pathname()]).toEqual([
                name === 'Welcome series' ? `workflow:${WORKFLOW_ID}` : `code:${CODE_EMAIL_ID}`,
                { pathname: '/messaging', peek, label },
                '/messaging',
            ])
        }
    )

    it.each<[string, () => void, Record<string, string>]>([
        [
            'the close button',
            () => fireEvent.click(element('messaging-hub-drawer-close')),
            { section: 'messages', range: '30d' },
        ],
        [
            'Escape',
            () =>
                fireEvent.keyDown(element('messaging-hub-drawer').closest('[role="dialog"]') as HTMLElement, {
                    key: 'Escape',
                    keyCode: 27,
                }),
            { section: 'messages', range: '30d' },
        ],
        [
            'another message',
            () => fireEvent.click(screen.getByText('Password reset')),
            { section: 'messages', range: '30d', peek: `code:${CODE_EMAIL_ID}` },
        ],
    ])(
        'asks before %s leaves a workflow with unsaved changes, and keeps it open on Keep editing',
        async (_, leave, afterDiscard) => {
            open('/messaging?section=messages&range=30d')
            fireEvent.click(await screen.findByText('Welcome series'))
            await waitFor(() =>
                expect(workflowLogic({ id: WORKFLOW_ID }).values.originalWorkflow?.name).toEqual('Welcome series')
            )
            fireEvent.click(screen.getByText('Rename workflow'))

            leave()
            const title = (await screen.findByText('Discard unsaved changes?')).textContent
            fireEvent.click(screen.getByText('Keep editing'))
            await waitFor(() => expect(screen.queryByText('Discard unsaved changes?')).not.toBeInTheDocument())
            const afterKeep = { ...router.values.searchParams }
            leave()
            fireEvent.click(await screen.findByText('Discard'))

            await waitFor(() => expect(router.values.searchParams).toEqual(afterDiscard))
            expect([title, afterKeep]).toEqual([
                'Discard unsaved changes?',
                { section: 'messages', range: '30d', peek: `workflow:${WORKFLOW_ID}` },
            ])
        }
    )

    it('asks the overview again after a save in the drawer, and not for opening a message', async () => {
        open('/messaging?section=messages')
        fireEvent.click(await screen.findByText('Password reset'))
        await screen.findByText('Code email tab: metrics')
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        const beforeSave = overviewRequests.length

        fireEvent.click(screen.getByText('Rename code email'))

        await waitFor(() => expect(overviewRequests).toHaveLength(2))
        expect(beforeSave).toEqual(1)
    })

    it('opens an email sent from code in the drawer on the tab its link names', async () => {
        open(`/messaging?section=messages&peek=code:${CODE_EMAIL_ID}&tab=sends`)

        expect(await screen.findByText('Code email tab: sends')).toBeInTheDocument()
    })

    it('shows Audience recipients without loading the overview, even when the overview fails', async () => {
        overviewReply = () => [500, { detail: 'Server error' }]
        open('/messaging?section=audience')

        await waitFor(() => element('messaging-hub-recipients'))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect([overviewRequests, document.querySelector('[data-attr="messaging-hub-load-error"]')]).toEqual([[], null])
    })

    it('asks for no overview on Calendar', async () => {
        open('/messaging?section=calendar')

        await waitFor(() => expect(otherHubRequests).toContain('send_calendar'))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect(overviewRequests).toEqual([])
    })

    it('keeps the Messages search bar when the server rejects the search, so the person can change it', async () => {
        overviewReply = () => [400, { detail: 'Invalid filter' }]
        open('/messaging?section=messages&mq=status%3Apaused')

        await waitFor(() => element('messaging-hub-load-error'))
        expect(element('messaging-hub-messages-search-input')).toBeInTheDocument()
    })

    it('opens Needs attention from the rail without the search that was applied', async () => {
        overviewReply = () => [
            200,
            overview({ attention: [{ ...message({ needs_attention: true }), sent: 120, email_sent: 120 }] }),
        ]
        open('/messaging?mq=status%3Apaused')
        await waitFor(() => element('messaging-hub-alerts-see-all'))

        fireEvent.click(element('messaging-hub-alerts-see-all'))

        await waitFor(() =>
            expect(router.values.searchParams).toEqual({ section: 'messages', mview: 'needs_attention' })
        )
    })

    it('drops words still being typed when the person picks a saved view, so the view keeps only its own search', async () => {
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        const search = element('messaging-hub-messages-search-input')
        fireEvent.change(search, { target: { value: 'status:paused ' } })
        await waitFor(() => expect(router.values.searchParams.mq).toEqual('status:paused'))
        await saveViewAs('Only paused')
        const all = [...document.querySelectorAll('[data-attr="messaging-hub-messages-view-built-in"]')].find((tab) =>
            tab.textContent?.startsWith('All')
        )
        fireEvent.click(all?.closest('[role="tab"]') as HTMLElement)
        fireEvent.keyDown(search, { key: 'Backspace' })
        await waitFor(() => expect(router.values.searchParams.mq).toBeUndefined())

        fireEvent.change(search, { target: { value: 'welcome' } })
        fireEvent.click(element('messaging-hub-messages-view-saved').closest('[role="tab"]') as HTMLElement)

        await waitFor(() => expect(router.values.searchParams.mq).toEqual('status:paused'))
        expect(search).toHaveValue('')
    })

    it('adds every filter in a pasted search at once', async () => {
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))

        fireEvent.paste(element('messaging-hub-messages-search-input'), {
            clipboardData: { getData: () => 'status:paused -channel:push' },
        })

        await waitFor(() => expect(router.values.searchParams.mq).toEqual('status:paused -channel:push'))
        expect(overviewRequests.at(-1)?.getAll('filter')).toEqual(['status:paused', '-channel:push'])
    })

    it('keeps a filter value over the length limit in the bar and says why it was not applied', async () => {
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        const typed = `tag:${'a'.repeat(256)} `

        fireEvent.change(element('messaging-hub-messages-search-input'), { target: { value: typed } })

        expect(await screen.findByText('A filter value can be up to 255 characters long.')).toBeInTheDocument()
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect([
            element('messaging-hub-messages-search-input'),
            router.values.searchParams.mq,
            overviewRequests.flatMap((request) => request.getAll('filter')),
        ]).toEqual([expect.anything(), undefined, []])
        expect(element('messaging-hub-messages-search-input')).toHaveValue(typed)
    })

    it('says where paging stops on the last page Messages can reach', async () => {
        overviewReply = () => [200, overview({ count: MAX_OFFSET * 2 })]
        open(`/messaging?section=messages&ms=${MAX_OFFSET}`)

        await waitFor(() =>
            expect(element('messaging-hub-messages-paging-cap')).toHaveTextContent(
                'Paging stops at 10,025 messages. Narrow the filters or the range to see the rest.'
            )
        )
    })

    it('shows each tag pick at once and saves the picks in order, so an earlier save never drops a later pick', async () => {
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Add tags'))
        const input = await screen.findByPlaceholderText('try "growth"')

        await userEvent.type(input, 'alpha{Enter}')
        await userEvent.type(input, 'beta{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        const shownWhileSaving = within(messageRow('Welcome series')).queryByText('beta') !== null
        tagSaves[0].release()
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        const shownAfterFirstSave = within(messageRow('Welcome series')).queryByText('beta') !== null
        tagSaves[1].release()

        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        await waitFor(() => expect(serverTags[WORKFLOW_ID]).toEqual(['alpha', 'beta']))
        expect([
            tagSaves.map(({ id, tags }) => ({ id, tags })),
            shownWhileSaving,
            shownAfterFirstSave,
            ['alpha', 'beta'].map((tag) => within(messageRow('Welcome series')).queryByText(tag) !== null),
        ]).toEqual([
            [
                { id: WORKFLOW_ID, tags: ['alpha'] },
                { id: WORKFLOW_ID, tags: ['alpha', 'beta'] },
            ],
            true,
            true,
            [true, true],
        ])
    })

    it("keeps a workflow's unsaved tags when another workflow's save refreshes the table", async () => {
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Add tags'))
        await userEvent.type(await screen.findByPlaceholderText('try "growth"'), 'alpha{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        await userEvent.click(document.body)
        fireEvent.click(within(messageRow('Password reset')).getByLabelText('Add tags'))
        await userEvent.type(await screen.findByPlaceholderText('try "growth"'), 'beta{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        await userEvent.click(document.body)
        const servedBeforeRename = overviewReply
        overviewReply = () => {
            const [status, body] = servedBeforeRename() as Reply
            const served = body as MessagingOverviewApi
            return [
                status,
                {
                    ...served,
                    messages: served.messages.map((row) =>
                        row.workflow_id === CODE_WORKFLOW_ID ? { ...row, name: 'Password reset email' } : row
                    ),
                },
            ]
        }

        tagSaves[1].release()
        await screen.findByText('Password reset email')
        const shownAfterRefresh = within(messageRow('Welcome series')).queryByText('alpha') !== null
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Edit tags'))
        await userEvent.type(await waitFor(() => element('workflow-list-tags-input')), 'gamma{Enter}')
        tagSaves[0].release()

        await waitFor(() => expect(tagSaves).toHaveLength(3))
        expect([shownAfterRefresh, tagSaves.map(({ id, tags }) => ({ id, tags }))]).toEqual([
            true,
            [
                { id: WORKFLOW_ID, tags: ['alpha'] },
                { id: CODE_WORKFLOW_ID, tags: ['beta'] },
                { id: WORKFLOW_ID, tags: ['alpha', 'gamma'] },
            ],
        ])
        tagSaves[2].release()
    })

    it('puts back the saved tags at once when a save fails, and the next pick saves on top of them', async () => {
        serverTags = { [WORKFLOW_ID]: ['alpha', 'beta'] }
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Edit tags'))
        const input = await waitFor(() => element('workflow-list-tags-input'))
        await userEvent.type(input, '{Backspace}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        const shownWhileSaving = within(messageRow('Welcome series')).queryByText('beta') !== null
        overviewReply = () => new Promise<Reply>(() => {})
        tagSaveFails = true

        tagSaves[0].release()

        await waitFor(() => expect(within(messageRow('Welcome series')).queryByText('beta')).toBeInTheDocument())
        tagSaveFails = false
        await userEvent.type(element('workflow-list-tags-input'), 'gamma{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        expect([shownWhileSaving, tagSaves.map(({ tags }) => tags)]).toEqual([
            false,
            [['alpha'], ['alpha', 'beta', 'gamma']],
        ])
        tagSaves[1].release()
    })

    it('keeps the original tag when a removal fails while an addition waits behind it', async () => {
        serverTags = { [WORKFLOW_ID]: ['alpha', 'beta'] }
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Edit tags'))
        const input = await waitFor(() => element('workflow-list-tags-input'))
        await userEvent.type(input, '{Backspace}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        await userEvent.type(element('workflow-list-tags-input'), 'gamma{Enter}')
        tagSaveFails = true

        tagSaves[0].release()

        await screen.findByText("Couldn't save the tags: Server error")
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        tagSaveFails = false
        tagSaves[1].release()
        await waitFor(() => expect(serverTags[WORKFLOW_ID]).toEqual(['alpha', 'beta', 'gamma']))
        await waitFor(() => expect(overviewRequests).toHaveLength(2))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect([
            tagSaves.map(({ tags }) => tags),
            ['alpha', 'beta', 'gamma'].map((tag) => within(messageRow('Welcome series')).queryByText(tag) !== null),
        ]).toEqual([
            [['alpha'], ['alpha', 'beta', 'gamma']],
            [true, true, true],
        ])
    })

    it("keeps a workflow's saved tags through an older refresh and a failed one, and the next pick saves on top of them", async () => {
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Add tags'))
        const input = await screen.findByPlaceholderText('try "growth"')
        await userEvent.type(input, 'alpha{Enter}')
        await userEvent.type(input, 'beta{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        await userEvent.click(document.body)
        fireEvent.click(within(messageRow('Password reset')).getByLabelText('Add tags'))
        await userEvent.type(await screen.findByPlaceholderText('try "growth"'), 'gamma{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        await userEvent.click(document.body)
        const served = overviewReply
        let answerOlderRefresh = (): void => {}
        overviewReply = () => {
            const [status, body] = served() as Reply
            const older = body as MessagingOverviewApi
            const renamed = older.messages.map((row) =>
                row.workflow_id === CODE_WORKFLOW_ID ? { ...row, name: 'Password reset email' } : row
            )
            return new Promise<Reply>((resolve) => {
                answerOlderRefresh = () => resolve([status, { ...older, messages: renamed }])
            })
        }

        // The other workflow's refresh asks before the first tag of this one is saved, so it answers without it.
        tagSaves[1].release()
        await waitFor(() => expect(overviewRequests).toHaveLength(2))
        tagSaves[0].release()
        await waitFor(() => expect(tagSaves).toHaveLength(3))
        answerOlderRefresh()
        await screen.findByText('Password reset email')
        const shownAfterOlderRefresh = ['alpha', 'beta'].map(
            (tag) => within(messageRow('Welcome series')).queryByText(tag) !== null
        )
        overviewReply = () => [500, { detail: 'Server error' }]
        tagSaves[2].release()
        await waitFor(() => expect(overviewRequests).toHaveLength(3))
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        const shownAfterFailedRefresh = ['alpha', 'beta'].map(
            (tag) => within(messageRow('Welcome series')).queryByText(tag) !== null
        )
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Edit tags'))
        await userEvent.type(await waitFor(() => element('workflow-list-tags-input')), 'delta{Enter}')

        await waitFor(() => expect(tagSaves).toHaveLength(4))
        expect([
            shownAfterOlderRefresh,
            shownAfterFailedRefresh,
            tagSaves.map(({ id, tags }) => ({ id, tags })),
        ]).toEqual([
            [true, true],
            [true, true],
            [
                { id: WORKFLOW_ID, tags: ['alpha'] },
                { id: CODE_WORKFLOW_ID, tags: ['gamma'] },
                { id: WORKFLOW_ID, tags: ['alpha', 'beta'] },
                { id: WORKFLOW_ID, tags: ['alpha', 'beta', 'delta'] },
            ],
        ])
        tagSaves[3].release()
    })

    it("keeps a workflow's saved tags when a newer overview leaves the workflow out, so a later pick keeps them", async () => {
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Add tags'))
        const input = await screen.findByPlaceholderText('try "growth"')
        await userEvent.type(input, 'alpha{Enter}')
        await userEvent.type(input, 'beta{Enter}')
        await userEvent.type(input, 'gamma{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        await userEvent.click(document.body)
        tagSaves[0].release()
        await waitFor(() => expect(tagSaves).toHaveLength(2))
        overviewReply = () => [200, overview({ messages: [MESSAGES[1]] })]

        fireEvent.change(element('messaging-hub-messages-search-input'), { target: { value: 'status:paused ' } })
        await waitFor(() => expect(screen.queryByText('Welcome series')).not.toBeInTheDocument())
        tagSaveFails = true
        tagSaves[1].release()

        await screen.findByText("Couldn't save the tags: Server error")
        await waitFor(() => expect(tagSaves).toHaveLength(3))
        expect(tagSaves.map(({ tags }) => tags)).toEqual([['alpha'], ['alpha', 'beta'], ['alpha', 'gamma']])
        tagSaves[2].release()
    })

    it("saves a project's queued tag picks to that project after a switch, and shows none of them in the new one", async () => {
        grantWorkflowEditing()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.click(within(messageRow('Welcome series')).getByLabelText('Add tags'))
        const input = await screen.findByPlaceholderText('try "growth"')
        await userEvent.type(input, 'alpha{Enter}')
        await userEvent.type(input, 'beta{Enter}')
        await waitFor(() => expect(tagSaves).toHaveLength(1))
        await userEvent.click(document.body)
        overviewReply = () => [200, overview()]
        teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, id: MOCK_TEAM_ID + 1 })
        await waitFor(() => expect(overviewRequests).toHaveLength(2))
        await waitFor(() => element('messaging-hub-messages-table'))

        tagSaves[0].release()

        await waitFor(() => expect(tagSaves).toHaveLength(2))
        tagSaves[1].release()
        await expectLogic(messagingOverviewLogic).toFinishAllListeners()
        expect([
            tagSaves.map(({ teamId, id, tags }) => ({ teamId, id, tags })),
            ['alpha', 'beta'].map((tag) => within(messageRow('Welcome series')).queryByText(tag) !== null),
            overviewRequests.length,
        ]).toEqual([
            [
                { teamId: MOCK_TEAM_ID, id: WORKFLOW_ID, tags: ['alpha'] },
                { teamId: MOCK_TEAM_ID, id: WORKFLOW_ID, tags: ['alpha', 'beta'] },
            ],
            [false, false],
            2,
        ])
    })

    it.each<[string, 'another view' | 'All, then a cleared search' | 'All in Messages from Overview']>([
        ['another saved view', 'another view'],
        ['All with its search cleared', 'All, then a cleared search'],
        ['All in Messages on Overview', 'All in Messages from Overview'],
    ])('puts back the filters of the saved view that browser Back returns to from %s', async (_, leave) => {
        const servedOverview = overviewReply
        overviewReply = () => {
            const [status, body] = servedOverview() as Reply
            const served = body as MessagingOverviewApi
            return [
                status,
                {
                    ...served,
                    attention: [{ ...served.messages[0], needs_attention: true, sent: 120, email_sent: 120 }],
                },
            ]
        }
        withBrowserHistory()
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        const search = element('messaging-hub-messages-search-input')
        fireEvent.change(search, { target: { value: 'tag:alpha ' } })
        await waitFor(() => expect(overviewRequests.at(-1)?.getAll('filter')).toEqual(['tag:alpha']))
        await saveViewAs('Alpha')
        const alphaSearch = window.location.search
        let requestsBeforeBack = 0
        if (leave === 'another view') {
            fireEvent.keyDown(search, { key: 'Backspace' })
            fireEvent.change(search, { target: { value: 'tag:beta ' } })
            await waitFor(() => expect(overviewRequests.at(-1)?.getAll('filter')).toEqual(['tag:beta']))
            await saveViewAs('Beta')
        } else if (leave === 'All in Messages from Overview') {
            fireEvent.click(element('messaging-hub-tab-overview'))
            fireEvent.click(await waitFor(() => element('messaging-hub-alerts-see-all')))
            await waitFor(() => expect(window.location.search).toContain('needs_attention'))
            requestsBeforeBack = overviewRequests.length
            // Back on Overview asks for the restored search already, so Back to Messages asks for nothing new.
            window.history.back()
            await waitFor(() => expect(window.location.search).not.toContain('needs_attention'))
        } else {
            const all = [...document.querySelectorAll('[data-attr="messaging-hub-messages-view-built-in"]')].find(
                (tab) => tab.textContent?.startsWith('All')
            )
            fireEvent.click(all?.closest('[role="tab"]') as HTMLElement)
            await waitFor(() => expect(window.location.search).not.toEqual(alphaSearch))
            fireEvent.keyDown(search, { key: 'Backspace' })
            await waitFor(() => expect(overviewRequests.at(-1)?.getAll('filter')).toEqual([]))
        }
        requestsBeforeBack ||= overviewRequests.length

        window.history.back()

        await waitFor(() => expect(element('messaging-hub-messages-search-chip')).toHaveTextContent('alpha'))
        await waitFor(() => expect(overviewRequests).toHaveLength(requestsBeforeBack + 1))
        expect([window.location.search, overviewRequests.at(-1)?.getAll('filter')]).toEqual([
            alphaSearch,
            ['tag:alpha'],
        ])
    })

    it('puts back the filters of a saved view that the link cannot carry when the page loads again', async () => {
        open('/messaging?section=messages')
        await waitFor(() => element('messaging-hub-messages-table'))
        fireEvent.change(element('messaging-hub-messages-search-input'), { target: { value: 'tag:onboarding ' } })
        await waitFor(() => expect(overviewRequests.at(-1)?.getAll('filter')).toEqual(['tag:onboarding']))
        fireEvent.click(element('messaging-hub-messages-view-save'))
        fireEvent.change(await screen.findByPlaceholderText('Name this view'), { target: { value: 'Onboarding' } })
        fireEvent.click(screen.getByText('Submit'))
        fireEvent.click(await screen.findByText('Onboarding'))
        await waitFor(() => expect(router.values.searchParams.mview).toBeTruthy())
        const savedUrl = `/messaging?section=messages&mview=${router.values.searchParams.mview}`
        cleanup()
        initKeaTests()
        overviewRequests = []

        open(savedUrl)

        await waitFor(() =>
            expect(document.querySelector('[data-attr="messaging-hub-messages-search-chip"]')).toHaveTextContent(
                'onboarding'
            )
        )
        await waitFor(() => expect(overviewRequests.at(-1)?.getAll('filter')).toEqual(['tag:onboarding']))
        expect(router.values.searchParams.mq).toBeUndefined()
    })

    it.each<[string, Reply, string[]]>([
        [
            'says what it could not load when sending health fails',
            [500, { detail: 'Server error' }],
            ["Couldn't load the provider breakdown.", "Couldn't load the workflow sending rates."],
        ],
        [
            'says the workflow list stops at the riskiest 50',
            [
                200,
                {
                    workflows: Array.from({ length: 50 }, (_, index) => ({
                        hog_flow_id: `wf-${index}`,
                        hog_flow_name: `Workflow ${index}`,
                        emails_sent: 100,
                        bounce_rate: 0,
                        complaint_rate: 0,
                        email_sending_paused: false,
                        email_sending_paused_at: null,
                        email_sending_paused_reason: '',
                    })),
                    isps: [],
                },
            ],
            ['Showing the top 50 workflows by risk. Use search to find others.'],
        ],
    ])('Health %s', async (_, reply, texts) => {
        reputationReply = () => reply
        open('/messaging?section=health')

        for (const text of texts) {
            expect(await screen.findByText(text)).toBeInTheDocument()
        }
    })

    it('says a Health search stops at its riskiest 50 matches, but not while it loads or after it fails', async () => {
        const fifty = Array.from({ length: 50 }, (_, index) =>
            healthWorkflow(`wf-${index}`, `Workflow ${index}`, false)
        )
        let answerSearch = (): void => {}
        let searchFails = false
        reputationReply = async (search) => {
            if (search) {
                await new Promise<void>((resolve) => {
                    answerSearch = resolve
                })
                if (searchFails) {
                    return [500, { detail: 'Server error' }]
                }
            }
            return [200, { workflows: fifty, isps: [] }]
        }
        const cap = (): string | null =>
            document.querySelector('[data-attr="messaging-hub-health-workflow-cap"]')?.textContent ?? null
        open('/messaging?section=health')
        await screen.findByText('Showing the top 50 workflows by risk. Use search to find others.')
        const searchBox = element('messaging-hub-health-workflow-search')

        fireEvent.change(searchBox, { target: { value: 'workflow' } })
        await waitFor(() => expect(reputationSearches.at(-1)).toBe('workflow'))
        const whileSearching = cap()
        answerSearch()
        await screen.findByText('Showing the top 50 matching workflows by risk. Narrow your search to find others.')
        searchFails = true
        fireEvent.change(searchBox, { target: { value: 'workflow 1' } })
        await waitFor(() => expect(reputationSearches.at(-1)).toBe('workflow 1'))
        answerSearch()
        await screen.findByText("Couldn't search the workflows.")

        expect([whileSearching, cap()]).toEqual([null, null])
    })

    it.each<[string, string, string, Record<string, string>, string]>([
        ['DKIM', 'LOW', 'Check DNS records', { section: 'channels' }, 'messaging-hub-channels-section'],
        ['BOUNCE', 'HIGH', 'View suppression list', { section: 'audience', sub: 'suppression' }, 'suppression-scene'],
        ['COMPLAINT', 'HIGH', 'Review topics', { section: 'audience', sub: 'topics' }, 'opt-out-scene'],
    ])(
        'opens the place that fixes a %s finding from its Health row',
        async (findingType, impact, label, search, panel) => {
            reputationReply = () => healthFinding(findingType, impact)
            open('/messaging?section=health')

            fireEvent.click(await screen.findByText(label))

            await waitFor(() => element(panel))
            expect([router.values.searchParams, document.querySelector('[data-attr="messaging-hub-health"]')]).toEqual([
                search,
                null,
            ])
        }
    )

    it('searches the Health workflows on the server and keeps the project status while the table is filtered', async () => {
        const welcome = healthWorkflow('wf-welcome', 'Welcome series', false)
        reputationReply = (search) => [
            200,
            { workflows: search ? [welcome] : [healthWorkflow('wf-renewal', 'Renewal', true), welcome], isps: [] },
        ]
        open('/messaging?section=health')
        await waitFor(() => expect(reputationSearches).toEqual(['']))
        await screen.findByText('Renewal stopped sending email')

        fireEvent.change(element('messaging-hub-health-workflow-search'), { target: { value: 'welcome' } })

        await waitFor(() => expect(reputationSearches.at(-1)).toBe('welcome'))
        const table = element('workflows-reputation-workflow-table')
        await waitFor(() => expect(within(table).queryByText('Renewal')).not.toBeInTheDocument())
        expect([
            within(table).queryByText('Welcome series') !== null,
            element('messaging-hub-reputation-status').textContent,
            screen.queryByText('Renewal stopped sending email') !== null,
        ]).toEqual([true, expect.stringContaining('At risk'), true])
    })

    it('waits for the project status when a Health search answers before the unfiltered load', async () => {
        const welcome = healthWorkflow('wf-welcome', 'Welcome series', false)
        let releaseProject = (): void => {}
        const projectLoaded = new Promise<void>((resolve) => {
            releaseProject = resolve
        })
        reputationReply = async (search) => {
            if (search) {
                return [200, { workflows: [welcome], isps: [] }]
            }
            await projectLoaded
            return [200, { workflows: [healthWorkflow('wf-renewal', 'Renewal', true), welcome], isps: [] }]
        }
        open('/messaging?section=health')
        await waitFor(() => expect(reputationSearches).toEqual(['']))

        fireEvent.change(element('messaging-hub-health-workflow-search'), { target: { value: 'welcome' } })
        const table = await waitFor(() => element('workflows-reputation-workflow-table'))
        await waitFor(() => expect(within(table).queryByText('Welcome series')).toBeInTheDocument())
        const statusWhileProjectLoads =
            document.querySelector('[data-attr="messaging-hub-reputation-status"]')?.textContent ?? null
        releaseProject()

        await waitFor(() => expect(element('messaging-hub-reputation-status')).toHaveTextContent('At risk'))
        expect([
            statusWhileProjectLoads,
            screen.queryByText('Renewal stopped sending email') !== null,
            within(element('workflows-reputation-workflow-table')).queryByText('Renewal'),
            within(element('workflows-reputation-workflow-table')).queryByText('Welcome series') !== null,
        ]).toEqual([null, true, null, true])
    })

    it('shows the project status as unavailable, with a retry, when only the unfiltered Health load fails', async () => {
        const welcome = healthWorkflow('wf-welcome', 'Welcome series', false)
        let projectFails = true
        reputationReply = (search) =>
            search
                ? [200, { workflows: [welcome], isps: [] }]
                : projectFails
                  ? [500, { detail: 'Server error' }]
                  : [200, { workflows: [healthWorkflow('wf-renewal', 'Renewal', true), welcome], isps: [] }]
        open('/messaging?section=health')
        await waitFor(() => element('messaging-hub-reputation-status-retry'))

        fireEvent.change(element('messaging-hub-health-workflow-search'), { target: { value: 'welcome' } })

        await waitFor(() =>
            expect(
                within(element('workflows-reputation-workflow-table')).queryByText('Welcome series')
            ).toBeInTheDocument()
        )
        await waitFor(() => expect(reputationSearches.filter((search) => !search)).toHaveLength(2))
        await waitFor(() => element('messaging-hub-reputation-status-retry'))
        const shown = [
            element('messaging-hub-reputation-status').textContent,
            document.querySelector('[data-attr="messaging-hub-reputation-retry"]') !== null,
        ]
        projectFails = false
        fireEvent.click(element('messaging-hub-reputation-status-retry'))

        await waitFor(() => expect(element('messaging-hub-reputation-status')).toHaveTextContent('At risk'))
        expect(shown).toEqual([expect.stringContaining('Unavailable'), true])
    })

    it('keeps the newest unfiltered Health answer when an older one arrives late', async () => {
        let releaseFirst = (): void => {}
        let unfiltered = 0
        reputationReply = async (search) => {
            if (search) {
                return [200, { workflows: [], isps: [] }]
            }
            unfiltered += 1
            if (unfiltered === 1) {
                await new Promise<void>((resolve) => {
                    releaseFirst = resolve
                })
                return [200, { workflows: [healthWorkflow('wf-renewal', 'Renewal', true)], isps: [] }]
            }
            return [200, { workflows: [healthWorkflow('wf-welcome', 'Welcome series', false)], isps: [] }]
        }
        open('/messaging?section=health')
        await waitFor(() => expect(reputationSearches).toEqual(['']))
        const searchBox = element('messaging-hub-health-workflow-search')
        fireEvent.change(searchBox, { target: { value: 'w' } })
        fireEvent.change(searchBox, { target: { value: '' } })
        await waitFor(() => expect(element('messaging-hub-reputation-status')).toHaveTextContent('Healthy'))

        releaseFirst()

        // The late answer's load is still a running listener, so this returns once that answer has been handled.
        await expectLogic(workflowsReputationLogic).toFinishAllListeners()
        expect([element('messaging-hub-reputation-status').textContent, unfiltered]).toEqual([
            expect.stringContaining('Healthy'),
            2,
        ])
    })

    it('keeps the project status loading when the Health search is cleared before the unfiltered load answers', async () => {
        const welcome = healthWorkflow('wf-welcome', 'Welcome series', false)
        let releaseProject = (): void => {}
        const projectLoaded = new Promise<void>((resolve) => {
            releaseProject = resolve
        })
        reputationReply = async (search) => {
            if (search) {
                return [200, { workflows: [welcome], isps: [] }]
            }
            await projectLoaded
            return [200, { workflows: [healthWorkflow('wf-renewal', 'Renewal', true), welcome], isps: [] }]
        }
        open('/messaging?section=health')
        await waitFor(() => expect(reputationSearches).toEqual(['']))
        const searchBox = element('messaging-hub-health-workflow-search')
        fireEvent.change(searchBox, { target: { value: 'welcome' } })
        await waitFor(() =>
            expect(
                within(element('workflows-reputation-workflow-table')).queryByText('Welcome series')
            ).toBeInTheDocument()
        )

        fireEvent.change(searchBox, { target: { value: '' } })

        await waitFor(() => expect(reputationSearches).toEqual(['', 'welcome', '']))
        const statusAfterClear =
            document.querySelector('[data-attr="messaging-hub-reputation-status"]')?.textContent ?? null
        releaseProject()
        await waitFor(() => expect(element('messaging-hub-reputation-status')).toHaveTextContent('At risk'))
        expect(statusAfterClear).toBeNull()
    })

    it('shows an error with a retry, not the unfiltered rows, when a Health search fails', async () => {
        const welcome = healthWorkflow('wf-welcome', 'Welcome series', false)
        let searchFails = true
        reputationReply = (search) =>
            !search
                ? [200, { workflows: [healthWorkflow('wf-renewal', 'Renewal', true), welcome], isps: [] }]
                : searchFails
                  ? [500, { detail: 'Server error' }]
                  : [200, { workflows: [welcome], isps: [] }]
        open('/messaging?section=health')
        await screen.findByText('Renewal stopped sending email')

        fireEvent.change(element('messaging-hub-health-workflow-search'), { target: { value: 'welcome' } })

        await screen.findByText("Couldn't search the workflows.")
        const tableShown = document.querySelector('[data-attr="workflows-reputation-workflow-table"]') !== null
        searchFails = false
        fireEvent.click(element('messaging-hub-health-search-retry'))
        const table = await waitFor(() => element('workflows-reputation-workflow-table'))
        await waitFor(() => expect(within(table).queryByText('Welcome series')).toBeInTheDocument())
        expect([
            tableShown,
            within(table).queryByText('Renewal'),
            element('messaging-hub-reputation-status').textContent,
        ]).toEqual([false, null, expect.stringContaining('At risk')])
    })

    it('marks a 90-day Engagement table as 30 days, and names a deleted email', async () => {
        const row = { template_id: null, code_email_id: null, sent: 10, delivered: 9, bounced: 1, complained: 0 }
        statsReply = [
            200,
            {
                results: [
                    { ...row, key: 'receipt', label: 'Receipt', opened: 4, clicked: 1, failed: 0 },
                    { ...row, key: 'deleted', label: '', opened: 2, clicked: 0, failed: 0 },
                ],
            },
        ]
        const caption = 'The send log keeps 30 days, so this shows the last 30 days.'
        open('/messaging?section=audience&sub=engagement&range=90d')

        await screen.findByText('Deleted email')
        const shownFor90Days = screen.queryByText(caption) !== null
        fireEvent.click(element('messaging-hub-range-7d'))

        await waitFor(() => expect(screen.queryByText(caption)).not.toBeInTheDocument())
        expect(shownFor90Days).toBe(true)
    })

    it.each<[number, number[]]>([
        [500, [500]],
        [403, []],
        [404, []],
    ])(
        'reports an Engagement stats failure with status %s to error tracking only when unexpected',
        async (status, reported) => {
            const captured: number[] = []
            const capture = jest
                .spyOn(posthog, 'captureException')
                .mockImplementation((error) => void captured.push((error as { status: number }).status))
            statsReply = [status, { detail: 'Request failed' }]
            open('/messaging?section=audience&sub=engagement')

            await waitFor(() => expect(engagementLogic.findMounted()?.values.templateStats).toBeTruthy())
            capture.mockRestore()
            expect(captured).toEqual(reported)
        }
    )
})
