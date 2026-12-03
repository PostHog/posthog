import bigDecimal from 'js-big-decimal'

import { logger } from '~/common/utils/logger'
import { aiCacheExclusiveFallbackCounter } from '~/ingestion/pipelines/ai/metrics'
import { PluginEvent } from '~/plugin-scaffold'

import { numericProperty, stringProperty } from './cost-utils'
import { ResolvedModelCost } from './providers/types'

const matchProvider = (event: PluginEvent, provider: string): boolean => {
    if (!event.properties) {
        return false
    }

    const normalizedProvider = provider.toLowerCase()
    const normalizedModel = stringProperty(event, '$ai_model')?.toLowerCase()
    const eventProvider = stringProperty(event, '$ai_provider')?.toLowerCase()

    if (eventProvider === normalizedProvider || normalizedModel?.includes(normalizedProvider)) {
        return true
    }

    // Claude models use Anthropic-style token counting regardless of provider (e.g., via Vertex)
    if (normalizedProvider === 'anthropic' && normalizedModel?.startsWith('claude')) {
        return true
    }

    return false
}

const usesInclusiveAnthropicInputTokens = (event: PluginEvent): boolean => {
    if (!event.properties) {
        return false
    }

    const provider = stringProperty(event, '$ai_provider')?.toLowerCase()
    const framework = stringProperty(event, '$ai_framework')?.toLowerCase()

    // Vercel AI Gateway reports input tokens inclusive of cache read/write tokens.
    return provider === 'gateway' && framework === 'vercel'
}

const hasNumericProperty = (event: PluginEvent, key: string): boolean => {
    const value = event.properties?.[key]
    return (
        (typeof value === 'number' && Number.isFinite(value)) ||
        (typeof value === 'string' && value.length > 0 && Number.isFinite(Number(value)))
    )
}

export const resolveCacheReportingExclusive = (event: PluginEvent, countFallback = true): boolean => {
    if (!event.properties) {
        return false
    }

    const explicit = event.properties['$ai_cache_reporting_exclusive']
    if (typeof explicit === 'boolean') {
        return explicit
    }

    const anthropicStyle = matchProvider(event, 'anthropic')
    if (anthropicStyle && !usesInclusiveAnthropicInputTokens(event)) {
        return true
    }

    const inputTokens = numericProperty(event, '$ai_input_tokens')
    const cacheReadTokens = numericProperty(event, '$ai_cache_read_input_tokens')
    const cacheWriteTokens = numericProperty(event, '$ai_cache_creation_input_tokens')
    const provablyExclusive = inputTokens < cacheReadTokens + cacheWriteTokens

    if (provablyExclusive && countFallback) {
        aiCacheExclusiveFallbackCounter.labels({ prior: anthropicStyle ? 'anthropic_inclusive' : 'inclusive' }).inc()
    }

    return provablyExclusive
}

const hasAnthropicCacheWriteBreakdown = (event: PluginEvent): boolean =>
    hasNumericProperty(event, '$ai_cache_creation_5m_input_tokens') &&
    hasNumericProperty(event, '$ai_cache_creation_1h_input_tokens')

const anthropicCacheWriteTokens = (event: PluginEvent): number =>
    hasAnthropicCacheWriteBreakdown(event)
        ? numericProperty(event, '$ai_cache_creation_5m_input_tokens') +
          numericProperty(event, '$ai_cache_creation_1h_input_tokens')
        : numericProperty(event, '$ai_cache_creation_input_tokens')

/** Prompt context tokens including cache; exclusive reporting leaves cache out of `$ai_input_tokens`. */
export const contextInputTokens = (event: PluginEvent): number => {
    const inputTokens = numericProperty(event, '$ai_input_tokens')
    if (!resolveCacheReportingExclusive(event, false)) {
        return inputTokens
    }
    const cacheWriteTokens = matchProvider(event, 'anthropic')
        ? anthropicCacheWriteTokens(event)
        : numericProperty(event, '$ai_cache_creation_input_tokens')
    return inputTokens + numericProperty(event, '$ai_cache_read_input_tokens') + cacheWriteTokens
}

/**
 * Clamp the residual text-token pool to zero when modality tokens are present
 * and the subtraction would push it negative. This guards against modality
 * counts that overlap with cache tokens or exceed the reported input total —
 * either case would otherwise produce a negative text contribution that
 * silently offsets the modality bill.
 */
const clampTextTokens = (value: string | number, hasModalityTokens: boolean): string | number => {
    if (!hasModalityTokens) {
        return value
    }
    const num = Number(value)
    return Number.isFinite(num) && num < 0 ? '0' : value
}

const warnMissingModalityRate = (
    event: PluginEvent,
    cost: ResolvedModelCost,
    modality: 'audio' | 'image' | 'audio_cache'
): void => {
    logger.warn('Missing modality rate; falling back to default rate', {
        modality,
        model: cost.model,
        provider: event.properties?.['$ai_provider'] || 'unknown',
    })
}

const computeAudioInputCost = (event: PluginEvent, cost: ResolvedModelCost, audioInputTokens: number): string => {
    if (audioInputTokens <= 0) {
        return '0'
    }
    if (cost.cost.audio === undefined) {
        warnMissingModalityRate(event, cost, 'audio')
        return bigDecimal.multiply(cost.cost.prompt_token, audioInputTokens)
    }
    return bigDecimal.multiply(cost.cost.audio, audioInputTokens)
}

const computeImageInputCost = (event: PluginEvent, cost: ResolvedModelCost, imageInputTokens: number): string => {
    if (imageInputTokens <= 0) {
        return '0'
    }
    if (cost.cost.image === undefined) {
        warnMissingModalityRate(event, cost, 'image')
        return bigDecimal.multiply(cost.cost.prompt_token, imageInputTokens)
    }
    return bigDecimal.multiply(cost.cost.image, imageInputTokens)
}

/**
 * Bill cached audio input tokens at the model's audio-cache rate. Falls back
 * to the text cache rate, then to `prompt_token × 0.5` (the same default
 * multiplier used by the standard cache-read fallback) when no rate is
 * configured. We emit a warning either way so missing rates are visible.
 */
const computeCachedAudioInputCost = (
    event: PluginEvent,
    cost: ResolvedModelCost,
    cachedAudioTokens: number
): string => {
    if (cachedAudioTokens <= 0) {
        return '0'
    }
    if (cost.cost.input_audio_cache !== undefined) {
        return bigDecimal.multiply(cost.cost.input_audio_cache, cachedAudioTokens)
    }
    warnMissingModalityRate(event, cost, 'audio_cache')
    if (cost.cost.cache_read_token !== undefined) {
        return bigDecimal.multiply(cost.cost.cache_read_token, cachedAudioTokens)
    }
    return bigDecimal.multiply(bigDecimal.multiply(cost.cost.prompt_token, 0.5), cachedAudioTokens)
}

const computeCachedImageInputCost = (
    event: PluginEvent,
    cost: ResolvedModelCost,
    cachedImageTokens: number
): string => {
    if (cachedImageTokens <= 0) {
        return '0'
    }
    const multiplier = matchProvider(event, 'anthropic') ? 0.1 : 0.5
    const rate =
        cost.cost.input_image_cache ??
        cost.cost.cache_read_token ??
        bigDecimal.multiply(cost.cost.prompt_token, multiplier)
    return bigDecimal.multiply(rate, cachedImageTokens)
}

export const calculateInputCost = (event: PluginEvent, cost: ResolvedModelCost): string => {
    if (!event.properties) {
        return '0'
    }

    const exclusive = resolveCacheReportingExclusive(event)
    event.properties['$ai_cache_reporting_exclusive'] = exclusive

    const inputTokens = numericProperty(event, '$ai_input_tokens')
    const cacheReadTokens = numericProperty(event, '$ai_cache_read_input_tokens')
    const audioInputTokens = numericProperty(event, '$ai_audio_input_tokens')
    const imageInputTokens = numericProperty(event, '$ai_image_input_tokens')

    // Cached audio is a subset of both audio_input and cache_read_input.
    // Clamp defensively so a malformed event can't produce a deduction that
    // exceeds either parent pool. The clamp is load-bearing — `cachedTextTokens`
    // below relies on `cachedAudioInputTokens <= cacheReadTokens` to stay
    // non-negative. This assumes audio_input is reported as the *total* audio
    // (cached + uncached), matching the OpenAI/Gemini convention; providers
    // that report audio_input as uncached-only with a disjoint cached pool
    // would under-bill here.
    const rawCachedAudioTokens = numericProperty(event, '$ai_cache_read_audio_tokens')
    const cachedAudioInputTokens = Math.max(0, Math.min(rawCachedAudioTokens, audioInputTokens, cacheReadTokens))
    const cachedNonAudioTokens = cacheReadTokens - cachedAudioInputTokens
    const rawCachedImageTokens = numericProperty(event, '$ai_cache_read_image_tokens')
    const cachedImageInputTokens = Math.max(0, Math.min(rawCachedImageTokens, imageInputTokens, cachedNonAudioTokens))

    // Audio/image input tokens are reported by providers (OpenAI, Gemini) as a subset
    // of the total input token count. We bill them separately at modality rates and
    // subtract them from the text pool to avoid double-counting at the prompt rate.
    const uncachedAudioInputTokens = audioInputTokens - cachedAudioInputTokens
    const uncachedImageInputTokens = imageInputTokens - cachedImageInputTokens
    const audioInputCost = computeAudioInputCost(event, cost, uncachedAudioInputTokens)
    const cachedAudioInputCost = computeCachedAudioInputCost(event, cost, cachedAudioInputTokens)
    const imageInputCost = computeImageInputCost(event, cost, uncachedImageInputTokens)
    const cachedImageInputCost = computeCachedImageInputCost(event, cost, cachedImageInputTokens)
    const modalityInputCost = bigDecimal.add(
        bigDecimal.add(audioInputCost, cachedAudioInputCost),
        bigDecimal.add(imageInputCost, cachedImageInputCost)
    )
    const hasModalityTokens = audioInputTokens > 0 || imageInputTokens > 0

    // boffin: Cached image tokens leave the text cache pool so they are billed only once.
    const cachedTextTokens = cachedNonAudioTokens - cachedImageInputTokens
    const imageTokensToSubtract = exclusive ? uncachedImageInputTokens : imageInputTokens

    if (matchProvider(event, 'anthropic')) {
        const cacheWrite5mTokens = numericProperty(event, '$ai_cache_creation_5m_input_tokens')
        const cacheWrite1hTokens = numericProperty(event, '$ai_cache_creation_1h_input_tokens')
        const hasCacheWriteBreakdown = hasAnthropicCacheWriteBreakdown(event)
        const cacheWriteTokens = anthropicCacheWriteTokens(event)

        const cacheWrite5mRate = cost.cost.cache_write_token ?? bigDecimal.multiply(cost.cost.prompt_token, 1.25)
        const cacheWrite1hRate =
            cost.cost.cache_write_1h_token ??
            (cost.provider === 'custom' && cost.cost.cache_write_token !== undefined
                ? cost.cost.cache_write_token
                : bigDecimal.multiply(cost.cost.prompt_token, 2))
        const writeCost = hasCacheWriteBreakdown
            ? bigDecimal.add(
                  bigDecimal.multiply(cacheWrite5mRate, cacheWrite5mTokens),
                  bigDecimal.multiply(cacheWrite1hRate, cacheWrite1hTokens)
              )
            : bigDecimal.multiply(cacheWrite5mRate, cacheWriteTokens)

        const cacheReadCost =
            cost.cost.cache_read_token !== undefined
                ? bigDecimal.multiply(cost.cost.cache_read_token, cachedTextTokens)
                : bigDecimal.multiply(bigDecimal.multiply(cost.cost.prompt_token, 0.1), cachedTextTokens)

        const totalCacheCost = bigDecimal.add(writeCost, cacheReadCost)
        const baseUncachedTokens = exclusive
            ? inputTokens
            : bigDecimal.subtract(bigDecimal.subtract(inputTokens, cachedTextTokens), cacheWriteTokens)
        const uncachedTextTokens = clampTextTokens(
            bigDecimal.subtract(bigDecimal.subtract(baseUncachedTokens, audioInputTokens), imageTokensToSubtract),
            hasModalityTokens
        )
        const uncachedCost = bigDecimal.multiply(cost.cost.prompt_token, uncachedTextTokens)

        return bigDecimal.add(bigDecimal.add(totalCacheCost, uncachedCost), modalityInputCost)
    }

    const cacheWriteTokens = numericProperty(event, '$ai_cache_creation_input_tokens')
    // Gemini's catalog write rate covers storage, not the input charge. Keep writes
    // in normal input pricing (including audio/image rates); storage needs a known duration.
    // https://cloud.google.com/vertex-ai/generative-ai/docs/context-cache/context-cache-overview#caching_storage_costs
    const isGeminiCatalogCost = cost.provider !== 'custom' && /(^|\/)gemini-/.test(cost.model.toLowerCase())
    const separateCacheWriteTokens = isGeminiCatalogCost ? 0 : cacheWriteTokens
    const baseRegularTokens = exclusive
        ? bigDecimal.add(inputTokens, isGeminiCatalogCost ? cacheWriteTokens : 0)
        : bigDecimal.subtract(bigDecimal.subtract(inputTokens, cachedTextTokens), separateCacheWriteTokens)
    const regularTextTokens = clampTextTokens(
        bigDecimal.subtract(bigDecimal.subtract(baseRegularTokens, audioInputTokens), imageTokensToSubtract),
        hasModalityTokens
    )

    let cacheReadCost: string

    if (cost.cost.cache_read_token !== undefined) {
        // Use explicit cache read cost if available
        cacheReadCost = bigDecimal.multiply(cost.cost.cache_read_token, cachedTextTokens)
    } else {
        // Use default multiplier of 0.5 for all providers when cache_read_token is not defined
        const multiplier = 0.5

        if (cachedNonAudioTokens > 0) {
            logger.warn('Using default cache read multiplier for model', {
                multiplier,
                model: cost.model,
                provider: event.properties['$ai_provider'] || 'unknown',
            })
        }

        cacheReadCost = bigDecimal.multiply(bigDecimal.multiply(cost.cost.prompt_token, multiplier), cachedTextTokens)
    }

    const cacheWriteRate = cost.cost.cache_write_token ?? cost.cost.prompt_token
    const cacheWriteCost = bigDecimal.multiply(cacheWriteRate, separateCacheWriteTokens)
    const regularCost = bigDecimal.multiply(cost.cost.prompt_token, regularTextTokens)

    return bigDecimal.add(bigDecimal.add(bigDecimal.add(cacheReadCost, cacheWriteCost), regularCost), modalityInputCost)
}
