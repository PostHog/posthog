import type { HogFunctionFilters } from '~/cdp/types'

import type { LogRecord } from '../log-record-avro'
import { parseFilterGroup } from '../sampling/compile-rules'
import { type FilterGroupNode, MAX_FILTER_GROUP_DEPTH, matchFilterGroup } from '../sampling/filter-group-match'

type CompiledLogFilter = { kind: 'all' } | { kind: 'invalid' } | { kind: 'group'; group: FilterGroupNode }

export type LogFilterResult = 'match' | 'skip' | 'invalid'

const ALL: CompiledLogFilter = { kind: 'all' }
const INVALID: CompiledLogFilter = { kind: 'invalid' }

// Function objects are reused across messages by the manager cache, so compile once per filters object.
const compiledCache = new WeakMap<HogFunctionFilters, CompiledLogFilter>()

/** True only for a well-formed tree of AND/OR groups with no leaves, within the depth limit. */
function isEmptyGroupTree(node: unknown, depth: number): boolean {
    if (depth > MAX_FILTER_GROUP_DEPTH || !node || typeof node !== 'object') {
        return false
    }
    const maybe = node as { type?: unknown; values?: unknown }
    if (!Array.isArray(maybe.values) || (maybe.type !== 'AND' && maybe.type !== 'OR')) {
        return false
    }
    return maybe.values.every((child) => isEmptyGroupTree(child, depth + 1))
}

function hasEmptyGroup(group: FilterGroupNode): boolean {
    return (
        group.values.length === 0 ||
        group.values.some((child) => 'values' in child && Array.isArray(child.values) && hasEmptyGroup(child))
    )
}

function compileFilterGroup(raw: unknown): CompiledLogFilter {
    if (raw === undefined || raw === null || isEmptyGroupTree(raw, 0)) {
        return ALL
    }
    const group = parseFilterGroup(raw)
    // An empty group next to real filters never matches, which would silently disable the function.
    return group && !hasEmptyGroup(group) ? { kind: 'group', group } : INVALID
}

export function compileLogTransformationFilter(filters: HogFunctionFilters | null | undefined): CompiledLogFilter {
    if (!filters) {
        return ALL
    }
    const cached = compiledCache.get(filters)
    if (cached) {
        return cached
    }
    let compiled: CompiledLogFilter
    try {
        compiled = compileFilterGroup(filters.filter_group)
    } catch {
        compiled = INVALID
    }
    compiledCache.set(filters, compiled)
    return compiled
}

/** `invalid` means the filter cannot be evaluated; callers treat it as a function failure, not a non-match. */
export function matchLogTransformationFilter(
    filters: HogFunctionFilters | null | undefined,
    record: LogRecord
): LogFilterResult {
    const compiled = compileLogTransformationFilter(filters)
    if (compiled.kind === 'all') {
        return 'match'
    }
    if (compiled.kind === 'invalid') {
        return 'invalid'
    }
    try {
        // A missing field matches negated operators, as in HogQL, so the filter selects what the Logs UI shows.
        return matchFilterGroup(compiled.group, record, 0, true) ? 'match' : 'skip'
    } catch {
        return 'invalid'
    }
}
