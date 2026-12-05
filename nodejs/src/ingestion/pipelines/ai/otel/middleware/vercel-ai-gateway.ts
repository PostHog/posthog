import { COSTED_AI_EVENT_TYPES } from '~/ingestion/common/ai-event-types'
import { finiteNumberOrUndefined } from '~/ingestion/pipelines/ai/costs/cost-utils'
import { PluginEvent } from '~/plugin-scaffold'

import { OtelLibraryMiddleware } from './types'

// https://vercel.com/docs/ai-gateway/observability-and-spend/trace-drains
const ATTRIBUTE_PREFIX = 'vercel.ai_gateway.'

const COST_TOTAL_KEY = 'vercel.ai_gateway.cost.total'
const COST_CURRENCY_KEY = 'vercel.ai_gateway.cost.currency'
const CREDENTIAL_TYPE_KEY = 'vercel.ai_gateway.credential.type'
const USER_ID_KEY = 'vercel.ai_gateway.user.id'

const RENAMED_ATTRIBUTES: Record<string, string> = {
    'gen_ai.usage.reasoning.output_tokens': '$ai_reasoning_tokens',
    'gen_ai.request.stream': '$ai_stream',
    'gen_ai.response.time_to_first_chunk': '$ai_time_to_first_token',
}

function renameAttributes(props: Record<string, unknown>): void {
    for (const [otelKey, phKey] of Object.entries(RENAMED_ATTRIBUTES)) {
        if (props[otelKey] !== undefined && props[phKey] === undefined) {
            props[phKey] = props[otelKey]
        }
        delete props[otelKey]
    }
}

// The cost total is the amount the gateway charged for the request, sent as a
// decimal string. A token-based estimate can differ from it, and users reconcile
// PostHog against the gateway bill, so the total is passed through. In the cases
// below the total is not the cost of the request, so the pipeline estimates the
// cost from the model and tokens instead:
// - With BYOK, the provider bills the inference directly and the gateway total
//   holds only its own surcharges.
// - A cost in another currency is not converted.
function gatewayCostUsd(props: Record<string, unknown>): number | undefined {
    if (props[CREDENTIAL_TYPE_KEY] === 'byok') {
        return undefined
    }
    const currency = props[COST_CURRENCY_KEY]
    if (currency !== undefined && (typeof currency !== 'string' || currency.toUpperCase() !== 'USD')) {
        return undefined
    }
    return finiteNumberOrUndefined(props[COST_TOTAL_KEY])
}

function process(event: PluginEvent, next: () => void): void {
    next()

    const props = event.properties
    if (!props) {
        return
    }

    renameAttributes(props)

    if (COSTED_AI_EVENT_TYPES.has(event.event) && props['$ai_total_cost_usd'] === undefined) {
        const cost = gatewayCostUsd(props)
        if (cost !== undefined) {
            props['$ai_total_cost_usd'] = cost
            props['$ai_cost_passthrough'] = true
        }
    }

    delete props[USER_ID_KEY]

    props['$ai_lib'] = 'opentelemetry/vercel-ai-gateway'
}

export const vercelAiGateway: OtelLibraryMiddleware = {
    name: 'vercel-ai-gateway',
    matches: (event) => Object.keys(event.properties ?? {}).some((key) => key.startsWith(ATTRIBUTE_PREFIX)),
    process,
}
