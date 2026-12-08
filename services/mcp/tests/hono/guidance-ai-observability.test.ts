import { describe, expect, it } from 'vitest'

import { GuidanceEngine } from '@/hono/guidance/engine'
import { MCP_GUIDANCE_AI_OBSERVABILITY_TRACE_RENDER_FLAG } from '@/hono/guidance/rules/ai-observability'

import { makeToolExecutorState } from '../shared/test-utils'
import { makeGuidanceRedis } from './helpers/guidance-redis-stubs'

describe('ai observability trace render guidance', () => {
    it.each([
        ['a trace read in a host that draws apps', true, false, 'ai-observability-trace-to-render'],
        ['a trace read in a host that cannot draw apps', false, false, undefined],
        ['a failed trace read', true, true, undefined],
    ])('%s', async (_label, renderUiEnabled, isError, expected) => {
        const state = makeToolExecutorState([{ name: 'query-llm-trace' }, { name: 'llma-trace-get' }], {
            renderUiEnabled,
            suppressAnalytics: false,
            toolFeatureFlags: { [MCP_GUIDANCE_AI_OBSERVABILITY_TRACE_RENDER_FLAG]: true },
        })
        const notice = await new GuidanceEngine(makeGuidanceRedis()).evaluate(state, {
            toolName: 'query-llm-trace',
            args: { query: { traceId: 'trace-1' } },
            isError,
        })
        expect(notice?.ruleId).toBe(expected)
    })
})
