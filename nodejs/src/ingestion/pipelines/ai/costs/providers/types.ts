export interface ModelCost {
    prompt_token: number
    completion_token: number
    cache_read_token?: number
    cache_write_token?: number
    cache_write_1h_token?: number
    request?: number
    web_search?: number
    image?: number
    image_output?: number
    audio?: number
    audio_output?: number
    input_audio_cache?: number
    input_image_cache?: number
    internal_reasoning?: number
    // Above this many context tokens, each long_context_* rate replaces its base rate.
    long_context_threshold?: number
    long_context_prompt_token?: number
    long_context_completion_token?: number
    long_context_cache_read_token?: number
    long_context_cache_write_token?: number
}

export type ModelCostByProvider = {
    default: ModelCost
} & Record<string, ModelCost | undefined>

/** Which catalog source priced the row's `default` tier in the gateway cost export. */
export type CostProvenance = 'feed' | 'curated' | 'manual'

export interface ModelCostRow {
    model: string
    provenance?: CostProvenance
    // Set when only one feed priced the row.
    single_source?: true
    cost: ModelCostByProvider
}

export interface ResolvedModelCost {
    model: string
    provider: string
    cost: ModelCost
}
