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
const FLOW_COPY = '01a24731-0000-4000-8000-0000000000c0'
const OPENED_AT = '2026-12-02T09:00:00.000Z'
const LOGS_OPENED_AT = '2026-12-02T09:05:00.000Z'
const IN_FLIGHT = { count: 3, by_action: { email: 2, delay: 1 }, position_unknown: 0 }
const TRIGGER = { id: 'trigger_node', type: 'trigger', name: 'Trigger', config: { type: 'event', filters: {} } }
const WORKFLOW = {
    id: FLOW_1,
    name: 'Welcome',
    status: 'active',
    trigger: { type: 'event' },
    actions: [TRIGGER],
    edges: [],
}
const sendsFor = (workflowId: string): Record<string, unknown>[] =>
    Array.from({ length: 25 }, (_, index) => ({
        workflow_id: workflowId,
        invocation_id: `run-${index + 1}`,
        action_id: 'email',
        distinct_id: `person-${index + 1}`,
        recipient: `person-${index + 1}@${workflowId.slice(-3)}.example.com`,
        subject: 'Welcome',
        status: 'delivered',
        sent_at: '2026-12-01T00:00:00Z',
        opened: false,
        clicked: false,
    }))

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
        (endpoint: string, body: (offset: number, limit: number, workflowId: string) => Record<string, unknown>) =>
        ({ request }: { request: Request }): [number, Record<string, unknown>] => {
            const params = new URL(request.url).searchParams
            logRequests.push({
                endpoint,
                workflowId: params.get('workflow_id'),
                offset: params.get('offset'),
                until: params.get('date_to'),
            })
            return [
                200,
                body(Number(params.get('offset')), Number(params.get('limit')), params.get('workflow_id') ?? ''),
            ]
        }

    beforeEach(() => {
        logRequests = []
        inFlightRequests = 0
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_email_log/': recordLogRequest(
                    'workflow',
                    (offset, limit, workflowId) => ({
                        results: sendsFor(workflowId).slice(offset, offset + limit),
                        has_more: offset + limit < 25,
                        engagement_events_enabled: true,
                    })
                ),
                '/api/projects/:team_id/transactional_email_log/': recordLogRequest('transactional', () => ({
                    results: [],
                    has_more: false,
                })),
                '/api/projects/:team_id/hog_flows/:id/': () => [200, WORKFLOW],
                '/api/projects/:team_id/hog_flows/:id/in_flight/': () => {
                    inFlightRequests += 1
                    return [200, IN_FLIGHT]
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

    afterEach(() => {
        logic.unmount()
        jest.useRealTimers()
    })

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

    it('pages the log over a window fixed when the log first loads, and starts a newly opened message from its first page', async () => {
        jest.useFakeTimers({ doNotFake: ['nextTick', 'queueMicrotask', 'setImmediate', 'setTimeout', 'setInterval'] })
        jest.setSystemTime(new Date(OPENED_AT))
        logic.actions.openPeek(MESSAGE)
        jest.setSystemTime(new Date(LOGS_OPENED_AT))
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setLogsPage(2)
        await expectLogic(logic).toFinishAllListeners()
        const secondPage =
            logic.values.logs?.state === 'loaded' ? logic.values.logs.rows.map((row) => row.recipient) : []
        logic.actions.openPeek({ ...MESSAGE, workflow_id: FLOW_2 })
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()
        const reopened = logic.values.logs?.state === 'loaded' ? logic.values.logs.rows[0].recipient : null

        expect(secondPage).toEqual(
            sendsFor(FLOW_1)
                .slice(20)
                .map((send) => send.recipient)
        )
        expect(reopened).toEqual(sendsFor(FLOW_2)[0].recipient)
        expect(logRequests.map(({ workflowId, offset }) => [workflowId, offset])).toEqual([
            [FLOW_1, '0'],
            [FLOW_1, '20'],
            [FLOW_2, '0'],
        ])
        expect([logRequests[0].until, logRequests[1].until]).toEqual([LOGS_OPENED_AT, LOGS_OPENED_AT])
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

    it('loads the in-flight count once, and only when the sender opens the Workflow tab', async () => {
        const { held, release } = heldResponse()
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/:id/in_flight/': async () => {
                    inFlightRequests += 1
                    await held
                    return [200, IN_FLIGHT]
                },
            },
        })
        logic.actions.openPeek(MESSAGE)
        await expectLogic(logic).toFinishAllListeners()
        const onOpen = inFlightRequests
        logic.actions.setPeekTab('workflow')
        await waitFor(() => expect(inFlightRequests).toBe(1))
        logic.actions.setPeekTab('audience')
        logic.actions.setPeekTab('workflow')
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([onOpen, inFlightRequests, logic.values.inFlight]).toEqual([0, 1, IN_FLIGHT])
    })

    it.each<[string, string, () => void]>([
        [
            'opened another message',
            '/messaging',
            () => {
                logic.actions.closePeek()
                logic.actions.openPeek({ ...MESSAGE, workflow_id: FLOW_2 })
            },
        ],
        ['went to another page of the list', '/messaging?page=2', () => router.actions.push('/messaging', { page: 2 })],
        [
            'left for the editor while the overview was still mounted',
            `/workflows/${FLOW_1}/workflow`,
            () => router.actions.push(`/workflows/${FLOW_1}/workflow`),
        ],
        [
            'left for the editor',
            `/workflows/${FLOW_1}/workflow`,
            () => {
                router.actions.push(`/workflows/${FLOW_1}/workflow`)
                logic.unmount()
                logic.mount()
            },
        ],
    ])('stays where the sender went when they %s before a duplicate finished', async (_, path, leave) => {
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
        router.actions.push('/messaging')
        logic.actions.openPeek(MESSAGE)
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.duplicateMessage()
        await waitFor(() => expect(creates).toBe(1))
        leave()
        release()
        await expectLogic(logic).toFinishAllListeners()

        const { pathname, search } = router.values.location
        expect(`${pathname}${search}`).toMatch(new RegExp(`${path.replace('?', '\\?')}$`))
    })

    it('makes one copy when the sender reopens a message whose copy is still being made', async () => {
        const { held, release } = heldResponse()
        const copies: { name: string; status: string; actions: { type: string }[] }[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/': async ({ request }) => {
                    const copy = (await request.json()) as { name: string; status: string; actions: { type: string }[] }
                    copies.push(copy)
                    await held
                    if (copy.actions.filter(({ type }) => type === 'trigger').length !== 1) {
                        return [400, { detail: 'A workflow needs exactly one trigger.' }]
                    }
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

        expect([copies, busyWhilePending, logic.values.duplicatingId]).toEqual([
            [expect.objectContaining({ name: 'Welcome (copy)', status: 'draft', actions: [TRIGGER], edges: [] })],
            FLOW_1,
            null,
        ])
    })

    it('keeps loading a newly opened message when the earlier message fails to load its workflow', async () => {
        const releases: Record<string, () => void> = {}
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/:id/': ({ params }) =>
                    new Promise((resolve) => {
                        releases[String(params.id)] = () =>
                            resolve(
                                params.id === FLOW_1 ? [500, { detail: 'nope' }] : [200, { ...WORKFLOW, id: FLOW_2 }]
                            )
                    }),
            },
        })
        logic.actions.openPeek(MESSAGE)
        logic.actions.closePeek()
        logic.actions.openPeek({ ...MESSAGE, workflow_id: FLOW_2 })
        await waitFor(() => expect(Object.keys(releases)).toHaveLength(2))
        releases[FLOW_1]()
        releases[FLOW_2]()
        await expectLogic(logic).toFinishAllListeners()

        await expectLogic(logic).toNotHaveDispatchedActions(['loadWorkflowFailure'])
        expect(logic.values.workflow?.id).toEqual(FLOW_2)
    })
})
