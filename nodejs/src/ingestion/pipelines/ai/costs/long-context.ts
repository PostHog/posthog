import { PluginEvent } from '~/plugin-scaffold'

import { contextInputTokens } from './input-costs'
import { ModelCost, ResolvedModelCost } from './providers/types'

/** Long-context rates apply only when context strictly exceeds the threshold, matching the gateway. */
export const applyLongContextRates = (
    event: PluginEvent,
    cost: ResolvedModelCost,
    exclusive: boolean
): ResolvedModelCost => {
    const base = cost.cost
    const threshold = base.long_context_threshold
    if (threshold === undefined || threshold <= 0 || contextInputTokens(event, exclusive) <= threshold) {
        return cost
    }
    const rates: ModelCost = {
        ...base,
        prompt_token: base.long_context_prompt_token ?? base.prompt_token,
        completion_token: base.long_context_completion_token ?? base.completion_token,
        cache_read_token: base.long_context_cache_read_token ?? base.cache_read_token,
        cache_write_token: base.long_context_cache_write_token ?? base.cache_write_token,
        // No long 1h write rate exists; unset, a 1h write bills at 2x the long prompt rate.
        cache_write_1h_token: undefined,
    }
    return { ...cost, cost: rates }
}
