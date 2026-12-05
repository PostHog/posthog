import { waitFor } from '@testing-library/react'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { messagingPeekLogic } from './messagingPeekLogic'

const FLOW_1 = '01a24731-0000-4000-8000-000000000001'
const FLOW_2 = '01a24731-0000-4000-8000-000000000002'
const FLOW_HIGHLIGHT = '01a24731-0000-4000-8000-000000000009'
const FLOW_MISSING = '01a24731-0000-4000-8000-000000000404'
const FLOW_COPY = '01a24731-0000-4000-8000-0000000000c0'

const MESSAGE: MessagingMessageApi = {
    workflow_id: FLOW_1,
    name: 'Welcome',
    kind: 'workflow',
    channels: ['email'],
    status: 'active',
    broadcast_state: null,
    is_code_send: false,
    code_email_id: null,
    template_id: null,
    email_sending_paused: false,
    paused: false,
    updated_at: '2026-12-01T00:00:00Z',
    needs_attention: false,
    attention_reasons: [],
    counts: {
        email_sent: 10,
        email_delivered: 9,
        email_opened: 4,
        email_clicked: 2,
        email_bounced: 1,
        email_bounced_hard: 1,
        email_complained: 0,
        email_failed: 0,
        push_sent: 0,
        push_skipped: 0,
        push_failed: 0,
        push_opened: 0,
        workflow_conversions: 1,
    },
    sent_delta_pct: null,
    sent_series: null,
    bounce_series: null,
    open_series: null,
    click_series: null,
}

function heldResponse(): { held: Promise<void>; release: () => void } {
    let release = (): void => {}
    const held = new Promise<void>((resolve) => {
        release = resolve
    })
    return { held, release }
}

describe('messagingPeekLogic', () => {
    let logic: ReturnType<typeof messagingPeekLogic.build>
    let logRequests: { endpoint: string; workflowId: string | null; offset: string | null; until: string | null }[]
    let inFlightRequests: number

    const recordLogRequest =
        (endpoint: string, body: (offset: string | null) => Record<string, unknown>) =>
        ({ request }: { request: Request }): [number, Record<string, unknown>] => {
            const params = new URL(request.url).searchParams
            logRequests.push({
                endpoint,
                workflowId: params.get('workflow_id'),
                offset: params.get('offset'),
                until: params.get('date_to'),
            })
            return [200, body(params.get('offset'))]
        }

    beforeEach(() => {
        logRequests = []
        inFlightRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_email_log/': recordLogRequest('workflow', (offset) => ({
                    results: [
                        {
                            invocation_id: `run-${offset}`,
                            action_id: 'email',
                            recipient: `person-${offset}@example.com`,
                            subject: 'Welcome',
                            status: 'delivered',
                            sent_at: '2026-12-01T00:00:00Z',
                            opened: false,
                            clicked: false,
                        },
                    ],
                    has_more: true,
                    engagement_events_enabled: true,
                })),
                '/api/projects/:team_id/transactional_email_log/': recordLogRequest('transactional', () => ({
                    results: [],
                    has_more: false,
                })),
                '/api/projects/:team_id/hog_flows/messaging_overview/': ({ request }: { request: Request }) => {
                    const workflowId = new URL(request.url).searchParams.get('workflow_ids')
                    return [
                        200,
                        {
                            messages:
                                workflowId === FLOW_HIGHLIGHT ? [{ ...MESSAGE, workflow_id: FLOW_HIGHLIGHT }] : [],
                        },
                    ]
                },
                '/api/projects/:team_id/hog_flows/:id/': () => [200, { id: FLOW_1, name: 'Welcome' }],
                '/api/projects/:team_id/hog_flows/:id/in_flight/': () => {
                    inFlightRequests += 1
                    return [200, { count: 0 }]
                },
            },
        })
        initKeaTests()
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOWS_EMAIL_ACTIVITY], {
            [FEATURE_FLAGS.WORKFLOWS_EMAIL_ACTIVITY]: true,
        })
        logic = messagingPeekLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    it.each<[string, Partial<MessagingMessageApi>, boolean, string[], string]>([
        [
            'a code send reads the transactional log',
            { kind: 'transactional', is_code_send: true },
            true,
            ['transactional'],
            'loaded',
        ],
        [
            'a code send reads the transactional log without the activity flag',
            { kind: 'transactional', is_code_send: true },
            false,
            ['transactional'],
            'loaded',
        ],
        ['a transactional template reads the workflow log', { kind: 'transactional' }, true, ['workflow'], 'loaded'],
        ['a broadcast reads the workflow log', { kind: 'broadcast' }, true, ['workflow'], 'loaded'],
        ['a workflow reads the workflow log', {}, true, ['workflow'], 'loaded'],
        ['a workflow without the activity flag reads no log', {}, false, [], 'unavailable'],
        ['a push-only message reads no log', { channels: ['push'] }, true, [], 'push'],
    ])('%s', async (_, overrides, activityEnabled, endpoints, state) => {
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WORKFLOWS_EMAIL_ACTIVITY]: activityEnabled })
        logic.actions.openPeek({ ...MESSAGE, ...overrides })
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()

        expect(logRequests.map(({ endpoint }) => endpoint)).toEqual(endpoints)
        expect(logRequests.every(({ workflowId }) => workflowId === FLOW_1)).toBe(true)
        expect(logic.values.logs?.state).toEqual(state)
    })

    it('pages the log over a fixed window and starts a newly opened message from its first page', async () => {
        logic.actions.openPeek(MESSAGE)
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setLogsPage(2)
        await expectLogic(logic).toFinishAllListeners()
        const secondPage =
            logic.values.logs?.state === 'loaded' ? logic.values.logs.rows.map((row) => row.recipient) : []
        logic.actions.openPeek({ ...MESSAGE, workflow_id: FLOW_2 })
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()

        expect(secondPage).toEqual(['person-20@example.com'])
        expect(logRequests.map(({ workflowId, offset }) => [workflowId, offset])).toEqual([
            [FLOW_1, '0'],
            [FLOW_1, '20'],
            [FLOW_2, '0'],
        ])
        expect(logRequests[0].until).toBeTruthy()
        expect(logRequests[1].until).toEqual(logRequests[0].until)
    })

    it.each<[number, string]>([
        [403, 'denied'],
        [404, 'denied'],
        [500, 'error'],
    ])('reads a %s from the log as %s', async (status, state) => {
        useMocks({ get: { '/api/projects/:team_id/workflow_email_log/': () => [status, { detail: 'nope' }] } })

        logic.actions.openPeek(MESSAGE)
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.logs?.state).toEqual(state)
    })

    it.each<[string, string]>([
        ['another message', FLOW_2],
        ['the same message opened again', FLOW_1],
    ])('drops a log that arrives after the sender opened %s', async (_, nextWorkflowId) => {
        const { held, release } = heldResponse()
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_email_log/': async () => {
                    await held
                    return [200, { results: [], has_more: false, engagement_events_enabled: true }]
                },
            },
        })

        logic.actions.openPeek(MESSAGE)
        logic.actions.setPeekTab('logs')
        logic.actions.closePeek()
        logic.actions.openPeek({ ...MESSAGE, workflow_id: nextWorkflowId })
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([logic.values.message?.workflow_id, logic.values.logs]).toEqual([nextWorkflowId, null])
    })

    it('loads the in-flight count only when the sender opens the Workflow tab', async () => {
        logic.actions.openPeek(MESSAGE)
        await expectLogic(logic).toFinishAllListeners()
        const onOpen = inFlightRequests
        logic.actions.setPeekTab('workflow')
        await expectLogic(logic).toFinishAllListeners()

        expect([onOpen, inFlightRequests, logic.values.inFlight]).toEqual([0, 1, { count: 0 }])
    })

    it.each<[string, string, MessagingMessageApi['kind'], number, string | null, string]>([
        [
            'opens the peek for a highlight that is not on the current page',
            FLOW_HIGHLIGHT,
            'workflow',
            200,
            FLOW_HIGHLIGHT,
            '/messaging',
        ],
        [
            'opens the editor when the highlight has no message in the range',
            FLOW_MISSING,
            'workflow',
            200,
            null,
            `/workflows/${FLOW_MISSING}`,
        ],
        [
            'opens the transactional list for a transactional highlight with no message in the range',
            FLOW_MISSING,
            'transactional',
            200,
            null,
            '/transactional',
        ],
        ['stays on the overview when the lookup fails', FLOW_HIGHLIGHT, 'workflow', 500, null, '/messaging'],
    ])('%s', async (_, workflowId, kind, status, peekedId, path) => {
        if (status !== 200) {
            useMocks({ get: { '/api/projects/:team_id/hog_flows/messaging_overview/': () => [status, {}] } })
        }
        router.actions.push('/messaging')
        logic.actions.openPeekForHighlight({ workflow_id: workflowId, name: 'Hidden', kind, value: 3 }, '30d')
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.message?.workflow_id ?? null).toEqual(peekedId)
        expect(router.values.location.pathname.includes(path)).toBe(true)
    })

    it('keeps the message the sender opened while a highlight lookup was still running', async () => {
        const { held, release } = heldResponse()
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': async () => {
                    await held
                    return [200, { messages: [{ ...MESSAGE, workflow_id: FLOW_HIGHLIGHT }] }]
                },
            },
        })

        logic.actions.openPeekForHighlight(
            { workflow_id: FLOW_HIGHLIGHT, name: 'Hidden', kind: 'workflow', value: 3 },
            '30d'
        )
        logic.actions.openPeek(MESSAGE)
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.message?.workflow_id).toEqual(FLOW_1)
    })

    it('looks a highlight up once when the sender clicks Open again while it loads', async () => {
        const { held, release } = heldResponse()
        let lookups = 0
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': async () => {
                    lookups += 1
                    await held
                    return [200, { messages: [{ ...MESSAGE, workflow_id: FLOW_HIGHLIGHT }] }]
                },
            },
        })
        const highlight = { workflow_id: FLOW_HIGHLIGHT, name: 'Hidden', kind: 'workflow' as const, value: 3 }

        logic.actions.openPeekForHighlight(highlight, '30d')
        logic.actions.openPeekForHighlight(highlight, '30d')
        const pending = logic.values.openingHighlightId
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([pending, lookups, logic.values.openingHighlightId, logic.values.message?.workflow_id]).toEqual([
            FLOW_HIGHLIGHT,
            1,
            null,
            FLOW_HIGHLIGHT,
        ])
    })

    it('stays on the overview when the sender closed the peek before a duplicate finished', async () => {
        const { held, release } = heldResponse()
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/': async () => {
                    await held
                    return [201, { id: FLOW_COPY, name: 'Welcome (copy)' }]
                },
            },
        })
        router.actions.push('/messaging')
        logic.actions.openPeek(MESSAGE)
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.duplicateMessage()
        logic.actions.closePeek()
        logic.actions.openPeek({ ...MESSAGE, workflow_id: FLOW_2 })
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([router.values.location.pathname.includes(FLOW_COPY), logic.values.message?.workflow_id]).toEqual([
            false,
            FLOW_2,
        ])
    })

    it('makes one copy when the sender reopens a message whose copy is still being made', async () => {
        const { held, release } = heldResponse()
        let creates = 0
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/': async () => {
                    creates += 1
                    await held
                    return [201, { id: FLOW_COPY, name: 'Welcome (copy)' }]
                },
            },
        })
        logic.actions.openPeek(MESSAGE)
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.duplicateMessage()
        logic.actions.closePeek()
        logic.actions.openPeek(MESSAGE)
        await waitFor(() => expect(logic.values.workflow).not.toBeNull())
        logic.actions.duplicateMessage()
        const busyWhilePending = logic.values.duplicatingId
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([creates, busyWhilePending, logic.values.duplicatingId]).toEqual([1, FLOW_1, null])
    })
})
