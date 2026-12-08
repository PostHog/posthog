import type { GuidanceRule } from '../rule-schema'

export const MCP_GUIDANCE_AI_OBSERVABILITY_TRACE_RENDER_FLAG = 'mcp-guidance-ai-observability-trace-render'

const rules: GuidanceRule[] = [
    {
        id: 'ai-observability-trace-to-render',
        flag: MCP_GUIDANCE_AI_OBSERVABILITY_TRACE_RENDER_FLAG,
        trigger: {
            tool: 'query-llm-trace',
            outcome: 'success',
            // Scouts and sandbox runs have no person watching, so a rendered trace reaches no one.
            presets: ['user'],
        },
        threshold: 1,
        maxPerSession: 1,
        suppressIfCalled: ['llma-trace-get'],
        requiresTool: ['render-ui', 'llma-trace-get'],
        text: [
            'This client can show this trace to the person with `render-ui` and `llma-trace-get`:',
            'its span tree, totals, timeline, and the input and output of each step.',
        ].join(' '),
    },
]

export default rules
