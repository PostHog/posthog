import type { Meta, StoryObj } from '@storybook/react'

import { mswDecorator } from '~/mocks/browser'

import type {
    TraceListApi,
    TraceListItemApi,
    TracePreviewApi,
} from 'products/ai_observability/frontend/generated/api.schemas'

import { RecentLlmChatsList } from './RecentLlmChatsList'

const TRACES_URL = '/api/projects/:team_id/ai_observability/traces/'
const PREVIEWS_URL = '/api/projects/:team_id/ai_observability/traces/previews/'

function trace(id: string, overrides: Partial<TraceListItemApi> = {}): TraceListItemApi {
    return {
        id,
        name: 'chat_completion',
        createdAt: '2026-01-14T21:30:00Z',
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
        ...overrides,
    }
}

function preview(traceId: string, overrides: Partial<TracePreviewApi> = {}): TracePreviewApi {
    return { traceId, input: null, output: null, inputMissingReason: null, outputMissingReason: null, ...overrides }
}

const chats: TraceListApi = {
    items: [
        trace('trace-long'),
        trace('trace-error', { createdAt: '2026-01-14T16:05:00Z', hasError: true, errorCount: 1 }),
        trace('trace-support', { createdAt: '2026-01-12T11:20:00Z', isSupportTrace: true }),
        trace('trace-too-large', { createdAt: '2026-01-09T08:00:00Z' }),
        trace('trace-no-message', { createdAt: '2026-01-02T14:45:00Z' }),
    ],
    counts: null,
    nextCursor: null,
}

const previews: { items: TracePreviewApi[] } = {
    items: [
        preview('trace-long', {
            input: 'Why did my weekly signups insight drop to zero on Monday? Nothing changed in our tracking code and the events still show up in the activity tab.',
        }),
        preview('trace-error', { input: 'Create a funnel from pageview to purchase' }),
        preview('trace-support', { input: 'Show me retention by plan' }),
        preview('trace-too-large', { inputMissingReason: 'too_large' }),
        preview('trace-no-message'),
    ],
}

const meta: Meta<typeof RecentLlmChatsList> = {
    title: 'Scenes-App/Support/RecentLlmChatsList',
    component: RecentLlmChatsList,
    parameters: {
        layout: 'padded',
        viewMode: 'story',
        mockDate: '2026-01-15',
        testOptions: { snapshotBrowsers: [] },
    },
    render: () => (
        // The sidebar's minimum width next to the chat.
        <div className="w-[300px]">
            <RecentLlmChatsList personId="018f2c1e-0000-7000-8000-000000000001" />
        </div>
    ),
}
export default meta

type Story = StoryObj<typeof RecentLlmChatsList>

export const Chats: Story = {
    decorators: [mswDecorator({ get: { [TRACES_URL]: chats }, post: { [PREVIEWS_URL]: previews } })],
}

export const NoChats: Story = {
    decorators: [mswDecorator({ get: { [TRACES_URL]: { items: [], counts: null, nextCursor: null } } })],
}

export const LoadFailed: Story = {
    decorators: [mswDecorator({ get: { [TRACES_URL]: () => [500, { detail: 'failed' }] } })],
}
