import { createHash } from 'node:crypto'

import type { HogFunctionMappingType, HogFunctionType } from '../types'
import { HogConfigurationError } from './hog-error-classification'

export type RebuildableInputsSource = {
    mapping?: { index: number; fingerprint: string }
}

const COMPILED_FILTER_KEYS = new Set(['bytecode', 'transpiled', 'bytecode_error', 'bytecode_contract'])

const stableJson = (value: unknown): string => {
    if (Array.isArray(value)) {
        return `[${value.map(stableJson).join(',')}]`
    }
    if (value && typeof value === 'object') {
        const entries = Object.entries(value)
            .filter(([, item]) => item !== undefined)
            .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        return `{${entries.map(([key, item]) => `${JSON.stringify(key)}:${stableJson(item)}`).join(',')}}`
    }
    return JSON.stringify(value ?? null)
}

export const mappingFingerprint = (mapping: HogFunctionMappingType): string => {
    const filters = Object.fromEntries(
        Object.entries(mapping.filters ?? {}).filter(([key]) => !COMPILED_FILTER_KEYS.has(key))
    )
    return createHash('sha256')
        .update(stableJson({ name: mapping.name ?? null, filters }))
        .digest('hex')
        .slice(0, 32)
}

export const rebuildableInputsSource = (
    hogFunction: HogFunctionType,
    mapping?: HogFunctionMappingType
): RebuildableInputsSource => {
    if (!mapping) {
        return {}
    }
    return {
        mapping: { index: hogFunction.mappings?.indexOf(mapping) ?? -1, fingerprint: mappingFingerprint(mapping) },
    }
}

const MAPPING_CHANGED_MESSAGE =
    'The mapping that created this invocation was changed or removed after the invocation was queued, so its inputs could not be built again.'

export const findRebuildMapping = (
    hogFunction: HogFunctionType,
    source: RebuildableInputsSource
): HogFunctionMappingType | undefined => {
    const mappings = hogFunction.mappings ?? []
    if (!source.mapping) {
        if (mappings.length > 0) {
            throw new HogConfigurationError(MAPPING_CHANGED_MESSAGE)
        }
        return undefined
    }

    const { index, fingerprint } = source.mapping
    const atIndex = mappings[index]
    if (atIndex && mappingFingerprint(atIndex) === fingerprint) {
        return atIndex
    }
    const matches = mappings.filter((mapping) => mappingFingerprint(mapping) === fingerprint)
    if (matches.length !== 1) {
        throw new HogConfigurationError(MAPPING_CHANGED_MESSAGE)
    }
    return matches[0]
}
