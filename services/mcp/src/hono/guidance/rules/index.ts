import { z } from 'zod'

import { guidanceRuleSchema, type GuidanceRule } from '../rule-schema'
import aiObservability from './ai-observability'
import errorTracking from './error-tracking'
import logs from './logs'
import messaging from './messaging'
import replay from './replay'
import sql from './sql'
import tracing from './tracing'

export const MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG = 'mcp-guidance-error-tracking-sd-activation'

export const GUIDANCE_RULES: readonly GuidanceRule[] = z
    .array(guidanceRuleSchema)
    .parse([...sql, ...errorTracking, ...replay, ...logs, ...tracing, ...aiObservability, ...messaging])

export const GUIDANCE_RULE_FLAGS: readonly string[] = [
    ...new Set(GUIDANCE_RULES.flatMap((rule) => (rule.flag ? [rule.flag] : []))),
    MCP_GUIDANCE_SELF_DRIVING_ACTIVATION_FLAG,
]
