// Invented data for the app stories. Importing the web trace page's fixtures instead would pull that page
// into the MCP build's import graph, which the MCP workflows' path filters would then have to cover.
import type {
    SessionListItemApi,
    SessionTurnApi,
    TraceMessageApi,
    TraceNodeApi,
    TraceNodeContentApi,
    TraceNodeDetailApi,
    TraceNodeKindEnumApi,
    TraceNodeRawApi,
    TraceNodeStatsApi,
} from '../../frontend/generated/api.schemas'
import type { LLMTraceData } from './LLMTraceView'

export function stats(overrides: Partial<TraceNodeStatsApi> = {}): TraceNodeStatsApi {
    return {
        costUsd: null,
        inputTokens: null,
        outputTokens: null,
        cacheReadTokens: null,
        cacheWriteTokens: null,
        latencyMs: null,
        ...overrides,
    }
}

export function message(
    id: string,
    role: TraceMessageApi['role'],
    parts: TraceMessageApi['parts'],
    sourceNodeId: string | null = null,
    isInternal = false
): TraceMessageApi {
    return { id, role, parts, isInternal, sourceNodeId }
}

export function sessionSummary(overrides: Partial<SessionListItemApi> = {}): SessionListItemApi {
    return {
        id: 'session-1',
        firstSeen: '2026-09-01T10:15:00Z',
        lastSeen: '2026-09-01T10:42:00Z',
        durationMs: 1_620_000,
        turnCount: 6,
        totals: stats({ costUsd: 0.0126, inputTokens: 11_040, outputTokens: 1_272, latencyMs: 13_860 }),
        erroredTurns: 0,
        totalsPartial: false,
        ...overrides,
    }
}

export function sessionTurnRow(overrides: Partial<SessionTurnApi> = {}): SessionTurnApi {
    return {
        id: 'trace-1',
        name: 'support-agent',
        createdAt: '2026-09-01T10:15:00Z',
        sessionId: 'session-1',
        totals: stats({ costUsd: 0.0021, inputTokens: 1_840, outputTokens: 212, latencyMs: 2_310 }),
        hasError: false,
        errorCount: 0,
        totalsPartial: false,
        costAndLatencyPartial: false,
        defaultNodeId: null,
        firstError: null,
        toolsCalled: [],
        isSupportTrace: false,
        review: null,
        waitSlow: false,
        silenceBeforeMs: null,
        ...overrides,
    }
}

export interface StoryTrace {
    data: LLMTraceData
    steps: Record<string, { detail: TraceNodeDetailApi; raw: TraceNodeRawApi }>
}

const TRACE_ID = 'trace_refund_7f3a'
const AGENT_ID = 'span_agent_run_51c2'
const PLAN_ID = 'gen_plan_0b9e'
const TOOL_ID = 'span_lookup_order_d4a1'
const ANSWER_ID = 'gen_answer_88f0'
const CREATED_AT = '2026-09-02T15:04:05.000Z'
const MODEL = 'gpt-4.1-mini'
const TOOL_ERROR = 'Order service timed out after 10 s'

const SYSTEM = 'You are the support assistant for an online store. Look up the order before you answer.'
const QUESTION = 'I was charged twice for order 4417. Can I get a refund for the duplicate?'
const ANSWER =
    'You were charged twice for order 4417. Refund R-2291 for $42.50 is open, and it reaches your card in 5 to 10 business days.'
const ORDER = {
    order_id: '4417',
    status: 'paid',
    charges: [
        { id: 'ch_1', amount: 42.5 },
        { id: 'ch_2', amount: 42.5 },
    ],
}

function node(
    id: string,
    kind: TraceNodeKindEnumApi,
    name: string,
    nodeStats: TraceNodeStatsApi,
    children: TraceNodeApi[] = [],
    model: string | null = null
): TraceNodeApi {
    return { id, kind, name, label: name, model, stats: nodeStats, hasError: false, children }
}

function step(
    id: string,
    kind: TraceNodeKindEnumApi,
    content: TraceNodeContentApi,
    properties: Record<string, unknown>,
    error: string | null = null
): StoryTrace['steps'][string] {
    const event = { name: kind === 'trace' ? '$ai_trace' : `$ai_${kind}`, uuid: id, timestamp: CREATED_AT }
    return {
        detail: {
            id,
            kind,
            error,
            metadata: { provider: null, temperature: null, sessionId: null, promptName: null, promptVersion: null },
            event,
            content,
        },
        raw: {
            id,
            kind,
            event: {
                ...event,
                properties: { $ai_trace_id: TRACE_ID, ...properties },
                ioKeys: { input: '$ai_input', output: '$ai_output_choices', tools: null },
            },
        },
    }
}

function messages(input: TraceMessageApi[], output: TraceMessageApi[]): TraceNodeContentApi {
    return { input: { kind: 'messages', messages: input }, output: { kind: 'messages', messages: output } }
}

function json(input: unknown, output: unknown): TraceNodeContentApi {
    return { input: { kind: 'json', value: input }, output: { kind: 'json', value: output } }
}

/** A support agent that looks up an order, then answers. With `toolError`, the order lookup fails. */
export function refundTrace({ toolError = false }: { toolError?: boolean } = {}): StoryTrace {
    const lookup = { kind: 'toolCall' as const, name: 'lookup_order', args: { order_id: '4417' } }
    const question = (sourceNodeId: string): TraceMessageApi[] => [
        message(`${sourceNodeId}-system`, 'system', [{ kind: 'text', text: SYSTEM }], sourceNodeId),
        message(`${sourceNodeId}-user`, 'user', [{ kind: 'text', text: QUESTION }], sourceNodeId),
    ]
    const answer = toolError ? "I couldn't reach the order service. Please try again in a few minutes." : ANSWER

    const tool = node(TOOL_ID, 'span', 'lookup_order', stats({ latencyMs: 640 }))
    const agent = node(AGENT_ID, 'span', 'support-agent', stats({ latencyMs: 3_800 }), [
        node(
            PLAN_ID,
            'generation',
            MODEL,
            stats({ costUsd: 0.0011, inputTokens: 412, outputTokens: 38, latencyMs: 1_200 }),
            [],
            MODEL
        ),
        tool,
        node(
            ANSWER_ID,
            'generation',
            MODEL,
            stats({ costUsd: 0.0018, inputTokens: 588, outputTokens: 96, latencyMs: 1_900 }),
            [],
            MODEL
        ),
    ])
    const root = node(
        TRACE_ID,
        'trace',
        'refund-assistant',
        stats({ costUsd: 0.0029, inputTokens: 1_000, outputTokens: 134, latencyMs: 3_900 }),
        [agent]
    )
    if (toolError) {
        for (const failed of [root, agent, tool]) {
            failed.hasError = true
        }
    }

    const steps: StoryTrace['steps'] = {
        [TRACE_ID]: step(TRACE_ID, 'trace', json({ question: QUESTION }, { answer }), {
            $ai_span_name: 'refund-assistant',
        }),
        [AGENT_ID]: step(
            AGENT_ID,
            'span',
            messages(
                [message(`${AGENT_ID}-user`, 'user', [{ kind: 'text', text: QUESTION }], AGENT_ID)],
                [message(`${AGENT_ID}-answer`, 'assistant', [{ kind: 'text', text: answer }], AGENT_ID)]
            ),
            { $ai_span_name: 'support-agent', $ai_parent_id: TRACE_ID }
        ),
        [PLAN_ID]: step(
            PLAN_ID,
            'generation',
            messages(question(PLAN_ID), [
                message(`${PLAN_ID}-call`, 'assistant', [{ ...lookup, result: null }], PLAN_ID),
            ]),
            {
                $ai_model: MODEL,
                $ai_provider: 'openai',
                $ai_parent_id: AGENT_ID,
                $ai_input_tokens: 412,
                $ai_output_tokens: 38,
            }
        ),
        [TOOL_ID]: step(
            TOOL_ID,
            'span',
            json({ order_id: '4417' }, toolError ? null : ORDER),
            {
                $ai_span_name: 'lookup_order',
                $ai_parent_id: AGENT_ID,
                ...(toolError ? { $ai_is_error: true, $ai_error: TOOL_ERROR } : {}),
            },
            toolError ? TOOL_ERROR : null
        ),
        [ANSWER_ID]: step(
            ANSWER_ID,
            'generation',
            messages(
                [
                    ...question(ANSWER_ID),
                    message(
                        `${ANSWER_ID}-call`,
                        'assistant',
                        [{ ...lookup, result: toolError ? { error: TOOL_ERROR } : ORDER }],
                        ANSWER_ID
                    ),
                ],
                [message(`${ANSWER_ID}-answer`, 'assistant', [{ kind: 'text', text: answer }], ANSWER_ID)]
            ),
            {
                $ai_model: MODEL,
                $ai_provider: 'openai',
                $ai_parent_id: AGENT_ID,
                $ai_input_tokens: 588,
                $ai_output_tokens: 96,
            }
        ),
    }

    return {
        data: {
            id: TRACE_ID,
            name: 'refund-assistant',
            createdAt: CREATED_AT,
            sessionId: null,
            totals: root.stats,
            hasError: toolError,
            errorCount: toolError ? 1 : 0,
            totalsPartial: false,
            costAndLatencyPartial: false,
            person: { distinctId: 'user-1', label: 'ana@example.com' },
            tree: [root],
            timeline: [
                {
                    id: TRACE_ID,
                    kind: 'trace',
                    name: 'refund-assistant',
                    depth: 0,
                    startMs: 0,
                    durationMs: 3_900,
                    hasError: toolError,
                },
                {
                    id: AGENT_ID,
                    kind: 'span',
                    name: 'support-agent',
                    depth: 1,
                    startMs: 20,
                    durationMs: 3_800,
                    hasError: toolError,
                },
                {
                    id: PLAN_ID,
                    kind: 'generation',
                    name: MODEL,
                    depth: 2,
                    startMs: 40,
                    durationMs: 1_200,
                    hasError: false,
                },
                {
                    id: TOOL_ID,
                    kind: 'span',
                    name: 'lookup_order',
                    depth: 2,
                    startMs: 1_260,
                    durationMs: 640,
                    hasError: toolError,
                },
                {
                    id: ANSWER_ID,
                    kind: 'generation',
                    name: MODEL,
                    depth: 2,
                    startMs: 1_920,
                    durationMs: 1_900,
                    hasError: false,
                },
            ],
            totalMs: 3_900,
            threadNodeIds: [],
            defaultNodeId: toolError ? TOOL_ID : ANSWER_ID,
            nodeIdsByAlias: {},
            git: null,
            _posthogUrl: 'https://us.posthog.com/project/1/ai-observability/traces/trace_refund_7f3a',
        },
        steps,
    }
}
