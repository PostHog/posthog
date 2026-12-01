import { expectLogic } from 'kea-test-utils'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type {
    TraceListApi,
    TraceListItemApi,
    TracePreviewApi,
} from 'products/ai_observability/frontend/generated/api.schemas'

import { recentLlmChatsLogic } from './recentLlmChatsLogic'

const PERSON_ID = '018f2c1e-0000-7000-8000-000000000001'

function trace(id: string): TraceListItemApi {
    return {
        id,
        name: 'chat',
        createdAt: '2026-01-05T10:00:00Z',
        sessionId: null,
        totals: {
            costUsd: null,
            inputTokens: null,
            outputTokens: null,
            cacheReadTokens: null,
            cacheWriteTokens: null,
            latencyMs: null,
        },
        hasError: false,
        errorCount: 0,
        totalsPartial: false,
        costAndLatencyPartial: false,
        defaultNodeId: null,
        firstError: null,
        toolsCalled: [],
        isSupportTrace: false,
        review: null,
    }
}

function preview(traceId: string, input: string): TracePreviewApi {
    return { traceId, input, output: null, inputMissingReason: null, outputMissingReason: null }
}

describe('recentLlmChatsLogic', () => {
    let logic: ReturnType<typeof recentLlmChatsLogic.build> | undefined
    let listAnswer: () => [number, TraceListApi | { detail: string }]
    let previewsAnswer: (traceIds: string[]) => [number, { items: TracePreviewApi[] } | { detail: string }]
    let listParams: Record<string, string>[]
    let previewRequests: string[][]

    async function mountAndLoad(): Promise<ReturnType<typeof recentLlmChatsLogic.build>> {
        const mounted = recentLlmChatsLogic({ personId: PERSON_ID })
        logic = mounted
        await expectLogic(mounted, () => {
            mounted.mount()
        }).toFinishAllListeners()
        return mounted
    }

    beforeEach(() => {
        listParams = []
        previewRequests = []
        listAnswer = () => [200, { items: [trace('trace-a'), trace('trace-b')], counts: null, nextCursor: null }]
        previewsAnswer = (traceIds) => [200, { items: traceIds.map((id) => preview(id, `question ${id}`)) }]
        useMocks({
            get: {
                '/api/projects/:team_id/ai_observability/traces/': ({ request }) => {
                    listParams.push(Object.fromEntries(new URL(request.url).searchParams))
                    return listAnswer()
                },
            },
            post: {
                '/api/projects/:team_id/ai_observability/traces/previews/': async ({ request }) => {
                    const { trace_ids } = (await request.json()) as { trace_ids: string[] }
                    previewRequests.push(trace_ids)
                    // The real endpoint refuses an empty list of trace IDs.
                    return trace_ids.length ? previewsAnswer(trace_ids) : [400, { detail: 'trace_ids is empty' }]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        resumeKeaLoadersErrors()
        logic?.unmount()
        logic = undefined
    })

    it("lists the person's chats, test accounts included, each with the message it answered", async () => {
        const mounted = await mountAndLoad()

        expect(listParams).toEqual([
            { person_id: PERSON_ID, date_from: '-30d', limit: '5', filter_test_accounts: 'false' },
        ])
        expect(mounted.values.chats).toEqual([
            { trace: trace('trace-a'), preview: preview('trace-a', 'question trace-a'), previewLoading: false },
            { trace: trace('trace-b'), preview: preview('trace-b', 'question trace-b'), previewLoading: false },
        ])
    })

    it('answers with no chats, and asks for no previews, when the person has none', async () => {
        listAnswer = () => [200, { items: [], counts: null, nextCursor: null }]

        const mounted = await mountAndLoad()

        expect(mounted.values).toMatchObject({ chats: [], tracesFailed: false })
        expect(previewRequests).toEqual([])
    })

    it('still lists the chats when their previews fail to load', async () => {
        silenceKeaLoadersErrors()
        previewsAnswer = () => [500, { detail: 'failed' }]

        const mounted = await mountAndLoad()

        expect(mounted.values.chats).toEqual([
            { trace: trace('trace-a'), preview: null, previewLoading: false },
            { trace: trace('trace-b'), preview: null, previewLoading: false },
        ])
    })

    it('reports a failed load and recovers on the next one', async () => {
        silenceKeaLoadersErrors()
        const succeed = listAnswer
        listAnswer = () => [500, { detail: 'failed' }]

        const mounted = await mountAndLoad()
        expect(mounted.values).toMatchObject({ chats: null, tracesFailed: true })

        listAnswer = succeed
        await expectLogic(mounted, () => mounted.actions.loadRecentLlmChats()).toFinishAllListeners()

        expect(mounted.values.tracesFailed).toBe(false)
        expect(mounted.values.chats).toHaveLength(2)
    })
})
