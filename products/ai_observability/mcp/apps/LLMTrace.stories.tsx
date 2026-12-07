import type { Meta, StoryObj } from '@storybook/react'

import type { McpApp } from '@posthog/mcp-ui'
import { McpThemeDecorator } from '@posthog/mcp-ui/storybook/decorator'

import { anthropicMessagesThinkingToolUse } from '../../frontend/redesign/trace/sampleFixtures/anthropicMessagesThinkingToolUse'
import { claudeCodePluginSession } from '../../frontend/redesign/trace/sampleFixtures/claudeCodePluginSession'
import { langchainCerebrasImageError } from '../../frontend/redesign/trace/sampleFixtures/langchainCerebrasImageError'
import { openaiAgentsWithEvals } from '../../frontend/redesign/trace/sampleFixtures/openaiAgentsWithEvals'
import type { SampleTraceFixture } from '../../frontend/redesign/trace/sampleFixtures/sampleTraceFixture'
import { type LLMTraceData, LLMTraceView } from './index'
import { flattenTree } from './traceTree'

const meta: Meta = {
    title: 'MCP Apps/AI observability/Traces',
    decorators: [McpThemeDecorator],
    parameters: {
        testOptions: {
            // McpThemeDecorator doesn't have dark mode built-in by default so just disable this to avoid duplicated snapshots
            skipDarkMode: true,
        },
    },
}
export default meta

type Story = StoryObj<{}>

const POSTHOG_URL = 'https://us.posthog.com/project/1/ai-observability/traces/example'

function traceData(fixture: SampleTraceFixture, overrides: Partial<LLMTraceData> = {}): LLMTraceData {
    const errorCount = flattenTree(fixture.tree).filter(({ node }) => node.hasError).length
    return {
        ...fixture.trace,
        name: fixture.header.name,
        hasError: fixture.header.hasError,
        errorCount,
        tree: fixture.tree,
        timeline: fixture.timeline.rows,
        totalMs: fixture.timeline.totalMs,
        threadNodeIds: [],
        defaultNodeId: fixture.initialNodeId,
        nodeIdsByAlias: {},
        git: null,
        _posthogUrl: POSTHOG_URL,
        ...overrides,
    }
}

/** A host that shows the app in the given mode and answers step and raw reads from the fixture. */
function fakeHost(fixture: SampleTraceFixture, displayMode: 'inline' | 'fullscreen'): McpApp {
    return {
        getHostContext: () => ({ displayMode, availableDisplayModes: ['inline', 'fullscreen'] }),
        addEventListener: () => {},
        removeEventListener: () => {},
        requestDisplayMode: async ({ mode }: { mode: string }) => ({ mode }),
        callServerTool: async ({ name, arguments: args }: { name: string; arguments: { node_id: string } }) => {
            const detail = fixture.details[args.node_id]
            const result =
                name === 'llma-trace-node-raw-get'
                    ? detail?.raw?.status === 'ready' && detail.raw.raw
                    : detail?.load.status === 'ready' && detail.load.node
            return result
                ? { content: [], structuredContent: result }
                : { isError: true, content: [{ type: 'text', text: 'Not found (404)' }] }
        },
    } as unknown as McpApp
}

// The views lay out with container queries, which need a fixed width rather than a shrink-wrapping story root.
function traceStory(fixture: SampleTraceFixture, overrides: Partial<LLMTraceData> = {}): Story {
    return {
        parameters: {
            mcpMaxWidth: 1040,
            testOptions: { waitForSelector: '[data-attr="llm-trace-step-content"]' },
        },
        render: () => (
            <div data-quill data-mcp-storybook className="w-[60rem]">
                <LLMTraceView
                    data={traceData(fixture, overrides)}
                    app={fakeHost(fixture, 'fullscreen')}
                    openLink={() => {}}
                />
            </div>
        ),
    }
}

export const TraceSmall: Story = traceStory(anthropicMessagesThinkingToolUse)
export const TraceNestedAgent: Story = traceStory(openaiAgentsWithEvals)
export const TraceWithError: Story = traceStory(langchainCerebrasImageError)
export const TracePartialTotals: Story = traceStory(claudeCodePluginSession, {
    totalsPartial: true,
    costAndLatencyPartial: true,
})

export const TraceInline: Story = {
    render: () => (
        <div data-quill data-mcp-storybook className="w-[40rem]">
            <LLMTraceView
                data={traceData(claudeCodePluginSession)}
                app={fakeHost(claudeCodePluginSession, 'inline')}
                openLink={() => {}}
            />
        </div>
    ),
}
