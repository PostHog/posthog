import { logger } from '~/common/utils/logger'
import { Properties } from '~/plugin-scaffold'

import { SERVICE_TIER_KEY_SUFFIXES, resolveModelCostForProvider, resolveProviderAliases } from './provider-matching'
import { gatewayCostsByModel, manualCostsByModel } from './providers'
import type { ModelCostRow, ResolvedModelCost } from './providers/types'

// Work around for new gemini models that require special cost calculations
const SPECIAL_COST_MODELS = ['gemini-2.5-pro-preview']

export enum CostModelSource {
    // Priced from the gateway export; the value is persisted in `$ai_cost_model_source` and must not change.
    Gateway = 'openrouter',
    Manual = 'manual',
    Custom = 'custom',
    Passthrough = 'passthrough',
}

export interface CostModelResult {
    cost: ResolvedModelCost
    source: CostModelSource
}

const ownRow = (table: Record<string, ModelCostRow | undefined>, key: string): ModelCostRow | undefined =>
    Object.hasOwn(table, key) ? table[key] : undefined

const findManualCost = (model: string): ModelCostRow | undefined => {
    const lowerCaseModel: string = model.toLowerCase()

    const exactMatch: ModelCostRow | undefined = ownRow(manualCostsByModel, lowerCaseModel)

    if (exactMatch) {
        return exactMatch
    }

    if (lowerCaseModel.includes('/')) {
        const withoutProvider: string = lowerCaseModel.split('/').pop() ?? lowerCaseModel

        return ownRow(manualCostsByModel, withoutProvider)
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

// The cost generator passes the gateway export to preview its matches.
export const findCostFromModel = (
    model: string,
    properties: Properties,
    costsByModel: Record<string, ModelCostRow> = gatewayCostsByModel
): CostModelResult | undefined => {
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

    const gatewayMatch: ModelCostRow | undefined = searchModelInCosts(model, costsByModel, provider, serviceTier)

    const resolvedGatewayMatch: ResolvedModelCost | undefined = gatewayMatch
        ? resolveModelCostForProvider(
              gatewayMatch.cost,
              resolveBedrockInferenceProfileProvider(model, gatewayMatch.cost, provider),
              gatewayMatch.model,
              serviceTier
          )
        : undefined

    if (resolvedGatewayMatch) {
        return { cost: resolvedGatewayMatch, source: CostModelSource.Gateway }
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

// Provider keys are short; a longer `$ai_provider` matches no key, so it is not resolved.
const MAX_PROVIDER_LENGTH = 128

const TIER_SUFFIXES: string[] = Object.values(SERVICE_TIER_KEY_SUFFIXES).flat()

/** A row carries the provider through the served tier's key or a base key, never another tier's key. */
const carriesProvider = (row: ModelCostRow, provider: string | undefined, serviceTier: unknown): boolean => {
    if (provider === undefined || provider.length > MAX_PROVIDER_LENGTH) {
        return false
    }
    const resolved = resolveModelCostForProvider(row.cost, provider, row.model, serviceTier)?.provider
    if (resolved === undefined || resolved === 'default') {
        return false
    }
    const servedSuffixes =
        typeof serviceTier === 'string' && Object.hasOwn(SERVICE_TIER_KEY_SUFFIXES, serviceTier)
            ? SERVICE_TIER_KEY_SUFFIXES[serviceTier]
            : []
    return !TIER_SUFFIXES.some((suffix) => resolved.endsWith(suffix) && !servedSuffixes.includes(suffix))
}

const MODEL_NAME_COLLATOR = new Intl.Collator('en-US')

/** Matches the generator's sort order; the code-point fallback keeps distinct names from tying. */
export const compareModelNames = (a: string, b: string): number =>
    MODEL_NAME_COLLATOR.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0)

const precedesByName = (candidate: ModelCostRow, current: ModelCostRow): boolean =>
    compareModelNames(candidate.model, current.model) < 0

export const bareModelName = (model: string): string => normalizeModelForMatching(model.split('/').pop() ?? model)

// Breaks step 2 ties so the result never depends on insertion order.
const preferSubMatch = (
    candidate: ModelCostRow,
    current: ModelCostRow,
    carries: (row: ModelCostRow) => boolean
): boolean => {
    const candidateCarries = carries(candidate)
    if (candidateCarries !== carries(current)) {
        return candidateCarries
    }
    if (candidate.model.length !== current.model.length) {
        return candidate.model.length < current.model.length
    }
    return precedesByName(candidate, current)
}

interface IndexedRow {
    row: ModelCostRow
    variants: string[]
    bareName: string
}

// Tables are built once and never mutated, so each keeps the index built on its first lookup.
const rowIndexes = new WeakMap<Record<string, ModelCostRow>, IndexedRow[]>()

const indexRows = (costsDict: Record<string, ModelCostRow>): IndexedRow[] => {
    let rows = rowIndexes.get(costsDict)
    if (rows === undefined) {
        rows = Object.values(costsDict).map((row) => ({
            row,
            variants: getModelMatchVariants(row.model),
            bareName: bareModelName(row.model),
        }))
        rowIndexes.set(costsDict, rows)
    }
    return rows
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

// Price-variant rows such as `openai/o4-mini:batch` only take part in fuzzy matching when the input
// names the same variant, so standard traffic is never priced from a batch or free row.
const isFuzzyCandidate =
    (lowerCaseModel: string) =>
    ({ row }: IndexedRow): boolean => {
        const separatorIndex = row.model.lastIndexOf(':')

        if (separatorIndex === -1) {
            return true
        }

        return lowerCaseModel.includes(row.model.slice(separatorIndex).toLowerCase())
    }

const searchModelInCosts = (
    model: string,
    costsDict: Record<string, ModelCostRow>,
    provider?: string,
    serviceTier?: unknown
): ModelCostRow | undefined => {
    const lowerCaseModel: string = model.toLowerCase()
    const carriesByRow = new Map<ModelCostRow, boolean>()
    const carries = (row: ModelCostRow): boolean => {
        let result = carriesByRow.get(row)
        if (result === undefined) {
            result = carriesProvider(row, provider, serviceTier)
            carriesByRow.set(row, result)
        }
        return result
    }

    // 1. Exact match keeps the model as-is (for example, `gpt-4` stays `gpt-4`)
    const cost: ModelCostRow | undefined = ownRow(costsDict, lowerCaseModel)

    if (cost) {
        return cost
    }

    // 2. Longest contained name handles extra suffixes (for example, `gpt-4.1-mini-2025` matches `gpt-4.1-mini`)
    let bestSubMatch: ModelCostRow | undefined = undefined

    let longestMatchLength: number = 0

    const modelVariants: string[] = getModelMatchVariants(model)
    const fuzzyRows = indexRows(costsDict).filter(isFuzzyCandidate(lowerCaseModel))

    for (const { row: entry, variants: entryVariants } of fuzzyRows) {
        for (const entryVariant of entryVariants) {
            for (const modelVariant of modelVariants) {
                if (containsAtWordStart(modelVariant, entryVariant)) {
                    if (
                        entryVariant.length > longestMatchLength ||
                        (entryVariant.length === longestMatchLength &&
                            bestSubMatch !== undefined &&
                            bestSubMatch !== entry &&
                            preferSubMatch(entry, bestSubMatch, carries))
                    ) {
                        longestMatchLength = entryVariant.length

                        bestSubMatch = entry
                    }

                    break
                }
            }
        }
    }

    if (bestSubMatch) {
        return bestSubMatch
    }

    // 3. Model inside a known name covers shortened inputs (for example, `gpt-4` matches `gpt-4-turbo`).
    // The first match in name order wins, unless a row with the same bare name carries the event's provider key.
    const superMatches = fuzzyRows.filter(({ variants }) =>
        variants.some((entryVariant) =>
            modelVariants.some((modelVariant) => containsAtWordStart(entryVariant, modelVariant))
        )
    )
    let firstSuperMatch: IndexedRow | undefined = undefined
    for (const entry of superMatches) {
        if (firstSuperMatch === undefined || precedesByName(entry.row, firstSuperMatch.row)) {
            firstSuperMatch = entry
        }
    }
    if (firstSuperMatch === undefined || carries(firstSuperMatch.row)) {
        return firstSuperMatch?.row
    }

    const tiedName = firstSuperMatch.bareName
    let carryingTie: ModelCostRow | undefined = undefined
    for (const { row: entry, bareName } of superMatches) {
        if (
            bareName === tiedName &&
            (carryingTie === undefined || precedesByName(entry, carryingTie)) &&
            carries(entry)
        ) {
            carryingTie = entry
        }
    }

    return carryingTie ?? firstSuperMatch.row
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
