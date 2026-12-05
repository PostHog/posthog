import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { messagingPeekLogic } from './messagingPeekLogic'

const MESSAGE: MessagingMessageApi = {
    workflow_id: 'flow-1',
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
    counts: {} as MessagingMessageApi['counts'],
    sent_delta_pct: null,
    sent_series: null,
    bounce_series: null,
    open_series: null,
    click_series: null,
}

describe('messagingPeekLogic', () => {
    let logic: ReturnType<typeof messagingPeekLogic.build>
    let logRequests: { endpoint: string; workflowId: string | null; offset: string | null }[]

    const recordLogRequest =
        (endpoint: string, body: Record<string, unknown>) =>
        ({ request }: { request: Request }): [number, Record<string, unknown>] => {
            const params = new URL(request.url).searchParams
            logRequests.push({ endpoint, workflowId: params.get('workflow_id'), offset: params.get('offset') })
            return [200, body]
        }

    beforeEach(() => {
        logRequests = []
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_email_log/': recordLogRequest('workflow', {
                    results: [],
                    has_more: true,
                    engagement_events_enabled: true,
                }),
                '/api/projects/:team_id/transactional_email_log/': recordLogRequest('transactional', {
                    results: [],
                    has_more: false,
                }),
                '/api/projects/:team_id/hog_flows/messaging_overview/': ({ request }: { request: Request }) => {
                    const workflowId = new URL(request.url).searchParams.get('workflow_ids')
                    return [200, { messages: workflowId === 'flow-9' ? [{ ...MESSAGE, workflow_id: 'flow-9' }] : [] }]
                },
                '/api/projects/:team_id/hog_flows/:id/': () => [200, { id: 'flow-1', name: 'Welcome' }],
                '/api/projects/:team_id/hog_flows/:id/in_flight/': () => [200, { count: 0 }],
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
        expect(logRequests.every(({ workflowId }) => workflowId === 'flow-1')).toBe(true)
        expect(logic.values.logs?.state).toEqual(state)
    })

    it('pages the log and starts a newly opened message from its first page', async () => {
        logic.actions.openPeek(MESSAGE)
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setLogsPage(2)
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.openPeek({ ...MESSAGE, workflow_id: 'flow-2' })
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()

        expect(logRequests).toEqual([
            { endpoint: 'workflow', workflowId: 'flow-1', offset: '0' },
            { endpoint: 'workflow', workflowId: 'flow-1', offset: '20' },
            { endpoint: 'workflow', workflowId: 'flow-2', offset: '0' },
        ])
    })

    it('tells a person without access to the log apart from a failed load', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_email_log/': () => [403, { detail: 'denied' }],
                '/api/projects/:team_id/transactional_email_log/': () => [500, { detail: 'boom' }],
            },
        })

        logic.actions.openPeek(MESSAGE)
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()
        const workflowState = logic.values.logs?.state
        logic.actions.openPeek({ ...MESSAGE, kind: 'transactional', is_code_send: true })
        logic.actions.setPeekTab('logs')
        await expectLogic(logic).toFinishAllListeners()

        expect([workflowState, logic.values.logs?.state]).toEqual(['denied', 'error'])
    })

    it('drops the log of a message the sender already left', async () => {
        let release = (): void => {}
        const held = new Promise<void>((resolve) => {
            release = resolve
        })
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
        logic.actions.openPeek({ ...MESSAGE, workflow_id: 'flow-2' })
        release()
        await expectLogic(logic).toFinishAllListeners()

        expect([logic.values.message?.workflow_id, logic.values.logs]).toEqual(['flow-2', null])
    })

    it.each<[string, string, string | null, boolean]>([
        ['opens the peek for a highlight that is not on the current page', 'flow-9', 'flow-9', false],
        ['opens the editor when the highlight has no message in the range', 'flow-404', null, true],
    ])('%s', async (_, workflowId, peekedId, editorOpened) => {
        router.actions.push('/')
        logic.actions.openPeekForHighlight(
            { workflow_id: workflowId, name: 'Hidden', kind: 'workflow', value: 3 },
            '30d'
        )
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.message?.workflow_id ?? null).toEqual(peekedId)
        expect(router.values.location.pathname.includes(`/workflows/${workflowId}`)).toBe(editorOpened)
    })
})
