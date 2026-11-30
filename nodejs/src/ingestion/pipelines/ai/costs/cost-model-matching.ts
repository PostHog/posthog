import { logger } from '~/common/utils/logger'
import { Properties } from '~/plugin-scaffold'

import { resolveModelCostForProvider, resolveProviderAliases } from './provider-matching'
import { manualCostsByModel, openRouterCostsByModel } from './providers'
import type { ModelCostRow, ResolvedModelCost } from './providers/types'

// Work around for new gemini models that require special cost calculations
const SPECIAL_COST_MODELS = ['gemini-2.5-pro-preview']

export enum CostModelSource {
    OpenRouter = 'openrouter',
    Manual = 'manual',
    Custom = 'custom',
    Passthrough = 'passthrough',
}

export interface CostModelResult {
    cost: ResolvedModelCost
    source: CostModelSource
}

const findManualCost = (model: string): ModelCostRow | undefined => {
    const lowerCaseModel: string = model.toLowerCase()

    const exactMatch: ModelCostRow | undefined = manualCostsByModel[lowerCaseModel]

    if (exactMatch) {
        return exactMatch
    }

    if (lowerCaseModel.includes('/')) {
        const withoutProvider: string = lowerCaseModel.split('/').pop() ?? lowerCaseModel

        return manualCostsByModel[withoutProvider]
    }

    return undefined
}

const resolveBedrockInferenceProfileProvider = (
    model: string,
    providerCosts: ModelCostRow['cost'],
    provider: string | undefined
): string | undefined => {
    if (!provider || resolveProviderAliases(provider) !== 'amazon-bedrock') {
        return provider
    }

    const lowerCaseModel = model.toLowerCase()
    const inferenceProfileArn =
        /^arn:(?:aws|aws-cn|aws-us-gov):bedrock:([a-z0-9-]+):\d{12}:inference-profile\/[^/]+$/.exec(lowerCaseModel)
    const arnProvider = inferenceProfileArn ? `amazon-bedrock-${inferenceProfileArn[1]}` : undefined

    if (arnProvider && providerCosts[arnProvider]) {
        return arnProvider
    }

    const modelId: string = lowerCaseModel.split('/').pop() ?? lowerCaseModel
    const profilePrefix: string = modelId.split('.')[0]
    const profileProviderPrefix = `amazon-bedrock-${profilePrefix}`

    if (providerCosts[profileProviderPrefix]) {
        return profileProviderPrefix
    }

    const regionalProviders = Object.keys(providerCosts).filter(
        (providerKey) => providerKey.startsWith(`${profileProviderPrefix}-`) && providerCosts[providerKey]
    )

    return regionalProviders.length === 1 ? regionalProviders[0] : provider
}

const getAiProvider = (properties: Properties): string | undefined => {
    const provider: unknown = properties['$ai_provider']

    return provider ? String(provider).toLowerCase() : undefined
}

// $ai_service_tier is the explicit served-tier signal: its writers (the ai-gateway, SDK
// versions that adopted it) assert the tier the provider reported serving, on success and
// error events alike. $ai_model_parameters.service_tier never prices: released SDKs wrote
// the requested tier there, and a request can be refused.
const getServedServiceTier = (properties: Properties): unknown => properties['$ai_service_tier']

export const findCostFromModel = (model: string, properties: Properties): CostModelResult | undefined => {
    const provider = getAiProvider(properties)
    const serviceTier = getServedServiceTier(properties)

    const manualMatch: ModelCostRow | undefined = findManualCost(model)

    const resolvedManualMatch: ResolvedModelCost | undefined = manualMatch
        ? resolveModelCostForProvider(
              manualMatch.cost,
              resolveBedrockInferenceProfileProvider(model, manualMatch.cost, provider),
              manualMatch.model,
              serviceTier
          )
        : undefined

    if (resolvedManualMatch) {
        return { cost: resolvedManualMatch, source: CostModelSource.Manual }
    }

    const openRouterMatch: ModelCostRow | undefined = searchModelInCosts(model, openRouterCostsByModel)

    const resolvedOpenRouterMatch: ResolvedModelCost | undefined = openRouterMatch
        ? resolveModelCostForProvider(
              openRouterMatch.cost,
              resolveBedrockInferenceProfileProvider(model, openRouterMatch.cost, provider),
              openRouterMatch.model,
              serviceTier
          )
        : undefined

    if (resolvedOpenRouterMatch) {
        return { cost: resolvedOpenRouterMatch, source: CostModelSource.OpenRouter }
    }

    logger.warn(`No cost found for model: ${model}${provider ? ` (provider: ${provider})` : ''}`)

    return undefined
}

const normalizeModelForMatching = (model: string): string =>
    model
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '-')
        .replace(/^-+|-+$/g, '')

const getModelMatchVariants = (model: string): string[] => {
    const lowerCaseModel = model.toLowerCase()
    const withoutProvider = lowerCaseModel.includes('/')
        ? (lowerCaseModel.split('/').pop() ?? lowerCaseModel)
        : lowerCaseModel

    const variants = new Set<string>([
        lowerCaseModel,
        normalizeModelForMatching(lowerCaseModel),
        withoutProvider,
        normalizeModelForMatching(withoutProvider),
    ])

    return Array.from(variants).filter((variant) => variant.length > 0)
}

const isWordCharacter = (character: string | undefined): boolean =>
    character !== undefined && /[a-z0-9]/.test(character)

// True when `needle` occurs in `haystack` at a position that does not start inside a word.
// For example, `o1` must not match inside `sao10k`.
const containsAtWordStart = (haystack: string, needle: string): boolean => {
    for (let index = haystack.indexOf(needle); index !== -1; index = haystack.indexOf(needle, index + 1)) {
        if (!isWordCharacter(haystack[index - 1])) {
            return true
        }
    }

    return false
}

// Price-variant rows such as `openai/o4-mini:batch` are only considered by the fuzzy steps when the
// input names the same variant, so standard traffic is never priced from a batch or free row.
const isFuzzyCandidate =
    (lowerCaseModel: string) =>
    (entry: ModelCostRow): boolean => {
        const separatorIndex = entry.model.lastIndexOf(':')

        if (separatorIndex === -1) {
            return true
        }

        return lowerCaseModel.includes(entry.model.slice(separatorIndex).toLowerCase())
    }

const searchModelInCosts = (model: string, costsDict: Record<string, ModelCostRow>): ModelCostRow | undefined => {
    const lowerCaseModel: string = model.toLowerCase()

    // 1. Exact match keeps the model as-is (for example, `gpt-4` stays `gpt-4`)
    const exactMatch: ModelCostRow | undefined = costsDict[lowerCaseModel]

    if (exactMatch) {
        return exactMatch
    }

    const candidates: ModelCostRow[] = Object.values(costsDict).filter(isFuzzyCandidate(lowerCaseModel))
    const modelVariants: string[] = getModelMatchVariants(model)

    // 2. Longest contained name handles extra suffixes (for example, `gpt-4-turbo-2024-04-09` matches `gpt-4`)
    let bestSubMatch: ModelCostRow | undefined = undefined
    let longestMatchLength: number = 0

    for (const entry of candidates) {
        for (const entryVariant of getModelMatchVariants(entry.model)) {
            const isLonger: boolean = entryVariant.length > longestMatchLength
            const isContained: boolean = modelVariants.some((modelVariant) =>
                containsAtWordStart(modelVariant, entryVariant)
            )

            if (isLonger && isContained) {
                longestMatchLength = entryVariant.length
                bestSubMatch = entry
            }
        }
    }

    if (bestSubMatch) {
        return bestSubMatch
    }

    // 3. Model inside a known name covers shortened inputs (for example, `gpt-4` matches `gpt-4-turbo`).
    // Only an unambiguous match is used: when several different rows contain the input, which one
    // is picked would depend on file order, so no price is returned instead.
    const shortenedMatches: ModelCostRow[] = candidates.filter((entry) =>
        getModelMatchVariants(entry.model).some((entryVariant) =>
            modelVariants.some((modelVariant) => containsAtWordStart(entryVariant, modelVariant))
        )
    )

    const distinctModels = new Set(shortenedMatches.map((entry) => entry.model))

    return distinctModels.size === 1 ? shortenedMatches[0] : undefined
}

export const requireSpecialCost = (aiModel: string): boolean => {
    const lowerAiModel = aiModel.toLowerCase()

    // TTS is a separate audio-only model, not a context-size variant of Pro.
    return (
        !lowerAiModel.endsWith('-tts') &&
        SPECIAL_COST_MODELS.some((model) => lowerAiModel.includes(model.toLowerCase()))
    )
}

export function getNewModelName(model: string, inputTokens: unknown): string {
    // Gemini 2.5 Pro Preview has a limit of 200k input tokens before the price changes, we store the other price in the :large suffix
    if (requireSpecialCost(model)) {
        const tokenCountExceeded = inputTokens ? Number(inputTokens) > 200000 : false

        return tokenCountExceeded ? 'gemini-2.5-pro-preview:large' : 'gemini-2.5-pro-preview'
    }

    return model
}
