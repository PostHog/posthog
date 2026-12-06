import { z } from 'zod'

import { PRODUCT_GUIDANCE_RULES } from '@/tools/generated/guidance-rules'

import { guidanceRuleSchema, type GuidanceRule } from '../rule-schema'
import sql from './sql'

export const MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG = 'mcp-guidance-error-tracking-sd-activation'

// The first rule that fires takes the call, so an `execute-sql` call that matches a sql rule and
// `error-tracking-sql-to-issues` gets the sql notice.
export const GUIDANCE_RULES: readonly GuidanceRule[] = z
    .array(guidanceRuleSchema)
    .parse([...sql, ...PRODUCT_GUIDANCE_RULES])

export const GUIDANCE_RULE_FLAGS: readonly string[] = [
    ...new Set(GUIDANCE_RULES.map((rule) => rule.flag)),
    MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG,
]
