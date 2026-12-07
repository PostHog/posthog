import type { Meta, StoryObj } from '@storybook/react'

import type { McpApp } from '@posthog/mcp-ui'
import { McpThemeDecorator } from '@posthog/mcp-ui/storybook/decorator'

import type { TraceMessageApi } from '../../frontend/generated/api.schemas'
import { makeSessionListItem, makeSessionTurn } from '../../frontend/redesign/sessions/testFixtures'
import { type LLMSessionData, LLMSessionView } from './index'
import type { LLMSessionTurn } from './sessionData'

const meta: Meta = {
    title: 'MCP Apps/AI observability/Session',
    decorators: [McpThemeDecorator],
    parameters: {
        mcpMaxWidth: 840,
        testOptions: {
            // McpThemeDecorator doesn't have dark mode built-in by default so just disable this to avoid duplicated snapshots
            skipDarkMode: true,
        },
    },
}
export default meta

type Story = StoryObj<{}>

function message(
    id: string,
    role: TraceMessageApi['role'],
    parts: TraceMessageApi['parts'],
    isInternal = false
): TraceMessageApi {
    return { id, role, parts, isInternal, sourceNodeId: `step-${id}` }
}

function turn(
    id: string,
    createdAt: string,
    input: TraceMessageApi[],
    output: TraceMessageApi[],
    overrides: Partial<LLMSessionTurn> = {}
): LLMSessionTurn {
    return {
        ...makeSessionTurn({ id, createdAt, name: 'support-agent' }),
        input: { kind: 'messages', messages: input },
        output: { kind: 'messages', messages: output },
        inputMissingReason: null,
        outputMissingReason: null,
        ...overrides,
    }
}

const data: LLMSessionData = {
    id: 'session-7c1e',
    session: makeSessionListItem({ id: 'session-7c1e', turnCount: 3, erroredTurns: 1 }),
    title: 'Why did my export fail last night?',
    person: { distinctId: 'user-1', label: 'ana@example.com' },
    turns: [
        turn(
            'trace-1',
            '2026-09-01T10:15:00Z',
            [message('m1', 'user', [{ kind: 'text', text: 'Why did my export fail last night?' }])],
            [
                message(
                    'm2',
                    'assistant',
                    [
                        {
                            kind: 'toolCall',
                            name: 'lookup_export',
                            args: { export_id: 'exp_42', include_attempts: true },
                            result: { status: 'failed', attempts: 3, last_error: 'HTTP 429 from destination' },
                        },
                    ],
                    true
                ),
                message('m3', 'assistant', [
                    {
                        kind: 'text',
                        text: [
                            'The export hit the destination rate limit at 02:14 and stopped after 3 retries.',
                            '',
                            'Here is what happened, step by step:',
                            '1. The nightly run started at 02:00 and sent 40,000 rows in the first batch.',
                            '2. The destination answered the second batch with HTTP 429.',
                            '3. The export waited 30 seconds and retried, then 60, then 120.',
                            '4. All three retries hit the same limit, so the run stopped and marked itself failed.',
                            '',
                            'To avoid this, lower the batch size in the export settings, or ask the destination to raise your limit.',
                        ].join('\n'),
                    },
                ]),
            ]
        ),
        turn(
            'trace-2',
            '2026-09-01T10:31:00Z',
            [message('m4', 'user', [{ kind: 'text', text: 'Can you rerun it now?' }])],
            [
                message('m5', 'assistant', [
                    { kind: 'text', text: 'I started a new run. It should finish in about 10 minutes.' },
                ]),
            ],
            { silenceBeforeMs: 900_000, waitSlow: true }
        ),
        turn('trace-3', '2026-09-01T10:42:00Z', [message('m6', 'user', [{ kind: 'text', text: 'Did it work?' }])], [], {
            hasError: true,
            firstError: 'Tool failed: export status timed out',
            outputMissingReason: null,
        }),
    ],
    nextCursor: null,
    _posthogUrl: 'https://us.posthog.com/project/1/ai-observability/sessions/session-7c1e',
}

function fakeHost(displayMode: 'inline' | 'fullscreen'): McpApp {
    return {
        getHostContext: () => ({ displayMode, availableDisplayModes: ['inline', 'fullscreen'] }),
        addEventListener: () => {},
        removeEventListener: () => {},
        requestDisplayMode: async ({ mode }: { mode: string }) => ({ mode }),
        callServerTool: async () => ({ isError: true, content: [{ type: 'text', text: 'Not available in stories' }] }),
    } as unknown as McpApp
}

// A fixed-height box that scrolls, like the side panel, so the sticky header shows.
export const Session: Story = {
    render: () => (
        <div data-quill data-mcp-storybook className="h-[34rem] w-[48rem] overflow-auto">
            <LLMSessionView data={data} app={fakeHost('fullscreen')} openLink={() => {}} />
        </div>
    ),
}

export const SessionInline: Story = {
    render: () => (
        <div data-quill data-mcp-storybook className="w-[40rem]">
            <LLMSessionView
                data={{ ...data, session: makeSessionListItem({ id: data.id, turnCount: 12 }) }}
                app={fakeHost('inline')}
                openLink={() => {}}
            />
        </div>
    ),
}
