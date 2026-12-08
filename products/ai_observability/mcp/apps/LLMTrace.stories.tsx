import type { Meta, StoryObj } from '@storybook/react'

import type { McpApp } from '@posthog/mcp-ui'
import { McpThemeDecorator } from '@posthog/mcp-ui/storybook/decorator'

import { LLMTraceView } from './index'
import { refundTrace, type StoryTrace } from './storyFixtures'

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

/** A host that shows the app in the given mode and answers step and raw reads from the fixture. */
function fakeHost(trace: StoryTrace, displayMode: 'inline' | 'fullscreen'): McpApp {
    return {
        getHostContext: () => ({ displayMode, availableDisplayModes: ['inline', 'fullscreen'] }),
        addEventListener: () => {},
        removeEventListener: () => {},
        requestDisplayMode: async ({ mode }: { mode: string }) => ({ mode }),
        callServerTool: async ({ name, arguments: args }: { name: string; arguments: { node_id: string } }) => {
            const step = trace.steps[args.node_id]
            const result = name === 'llma-trace-node-raw-get' ? step?.raw : step?.detail
            return result
                ? { content: [], structuredContent: result }
                : { isError: true, content: [{ type: 'text', text: 'Not found (404)' }] }
        },
    } as unknown as McpApp
}

// The views lay out with container queries, which need a fixed width rather than a shrink-wrapping story root.
function traceStory(trace: StoryTrace): Story {
    return {
        parameters: {
            mcpMaxWidth: 1040,
            testOptions: { waitForSelector: '[data-attr="llm-trace-step-content"]' },
        },
        render: () => (
            <div data-quill data-mcp-storybook className="w-[60rem]">
                <LLMTraceView data={trace.data} app={fakeHost(trace, 'fullscreen')} openLink={() => {}} />
            </div>
        ),
    }
}

const refund = refundTrace()

export const Trace: Story = traceStory(refund)
export const TraceWithError: Story = traceStory(refundTrace({ toolError: true }))
export const TracePartialTotals: Story = traceStory({
    ...refund,
    data: { ...refund.data, totalsPartial: true, costAndLatencyPartial: true },
})

export const TraceInline: Story = {
    render: () => (
        <div data-quill data-mcp-storybook className="w-[40rem]">
            <LLMTraceView data={refund.data} app={fakeHost(refund, 'inline')} openLink={() => {}} />
        </div>
    ),
}
