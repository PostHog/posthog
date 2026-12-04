/**
 * Per-record property filter evaluator for log drop rules.
 *
 * Mirrors the operator semantics in `posthog/hogql/property.py` (`_expr_to_compare_op`)
 * and the Rust flag matcher (`rust/feature-flags/src/properties/property_matching.rs`).
 * Keep the operator arms aligned; if you change one side, change the others.
 *
 * - `is_set` / `is_not_set` are the only operators that match a missing override.
 * - Date operators (is_date_before / after / exact) are intentionally omitted —
 *   the drop rule UI does not surface them and ingestion has no need.
 * - Unknown operators return false (no match → don't drop). Dropping is
 *   irreversible, so defaults are conservative.
 * - Regex evaluation uses RE2 (linear-time, no catastrophic backtracking) via
 *   `createTrackedRE2`, matching the rest of `nodejs/src/cdp/` for ReDoS safety.
 *   RE2 does not support lookahead / lookbehind / backreferences — a pattern
 *   using those fails to compile and the leaf permanently no-matches.
 */
import type RE2 from 're2'

import { createTrackedRE2 } from '~/common/utils/tracked-re2'

export type SupportedPropertyOperator =
    | 'exact'
    | 'is_not'
    | 'is_set'
    | 'is_not_set'
    | 'icontains'
    | 'not_icontains'
    | 'starts_with'
    | 'not_starts_with'
    | 'ends_with'
    | 'not_ends_with'
    | 'regex'
    | 'not_regex'
    | 'gt'
    | 'gte'
    | 'lt'
    | 'lte'
    | 'in'
    | 'not_in'

/**
 * Leaf filter shape — mirrors the AnyPropertyFilter wire format. `_compiledRegex`
 * is populated by `parseFilterGroup` for `regex` / `not_regex` leaves so the hot
 * path does not allocate a fresh regex per log record. `null` means the pattern
 * failed to compile under RE2 (invalid syntax, lookahead, etc.) and the leaf
 * will never match.
 */
export interface PropertyFilterLeaf {
    key: string
    operator?: string
    value?: string | number | boolean | (string | number | boolean)[] | null
    type?: string
    /** Internal — set during compile, do not write from outside compile-rules. */
    _compiledRegex?: RE2 | null
}

/** Pre-compile a regex pattern for a leaf with the same flags `matchPropertyFilter` uses. */
export function compileLeafRegex(pattern: unknown): RE2 | null {
    try {
        // Python source uses re.DOTALL | re.IGNORECASE — same as RE2 `s` + `i` flags.
        return createTrackedRE2(String(pattern), 'is', 'logs-sampling:property-filter-regex')
    } catch {
        return null
    }
}

const NEGATED_OPERATORS: ReadonlySet<string> = new Set([
    'is_not',
    'not_in',
    'not_icontains',
    'not_starts_with',
    'not_ends_with',
    'not_regex',
])

/** `missingMatchesNegated` gives a missing value HogQL's meaning: it matches every negated operator. */
export function matchPropertyFilter(
    filter: PropertyFilterLeaf,
    overrideValue: string | number | boolean | null | undefined,
    missingMatchesNegated: boolean = false
): boolean {
    const operator = (filter.operator ?? 'exact') as SupportedPropertyOperator
    const value = filter.value

    if (operator === 'is_set') {
        return overrideValue !== undefined && overrideValue !== null && overrideValue !== ''
    }
    if (operator === 'is_not_set') {
        return overrideValue === undefined || overrideValue === null || overrideValue === ''
    }

    // For every remaining operator, a missing override never matches unless the caller opts into HogQL semantics.
    if (overrideValue === undefined || overrideValue === null) {
        return missingMatchesNegated && NEGATED_OPERATORS.has(operator)
    }

    // A missing filter value never matches either — without this guard, the
    // operators below silently coerce `undefined` to the literal string
    // `"undefined"` and match any log line containing that substring.
    // `is_set` / `is_not_set` above are the only operators that legitimately
    // run without a filter value.
    if (value === undefined || value === null) {
        return false
    }

    if (operator === 'exact' || operator === 'in') {
        return matchExact(value, overrideValue)
    }
    if (operator === 'is_not' || operator === 'not_in') {
        return !matchExact(value, overrideValue)
    }

    if (operator === 'icontains') {
        return String(overrideValue).toLowerCase().includes(String(value).toLowerCase())
    }
    if (operator === 'not_icontains') {
        return !String(overrideValue).toLowerCase().includes(String(value).toLowerCase())
    }

    if (operator === 'starts_with' || operator === 'not_starts_with') {
        const matches = String(overrideValue).toLowerCase().startsWith(String(value).toLowerCase())
        return operator === 'starts_with' ? matches : !matches
    }
    if (operator === 'ends_with' || operator === 'not_ends_with') {
        const matches = String(overrideValue).toLowerCase().endsWith(String(value).toLowerCase())
        return operator === 'ends_with' ? matches : !matches
    }

    if (operator === 'regex' || operator === 'not_regex') {
        // Prefer the compile-time regex if `parseFilterGroup` stamped one onto the
        // leaf. `_compiledRegex === null` means the pattern failed to compile and
        // the leaf should never match (mirrors the catch branch below).
        let rx: RE2 | null | undefined = filter._compiledRegex
        if (rx === undefined) {
            // Fallback for callers that didn't pre-compile (mostly tests).
            rx = compileLeafRegex(value)
        }
        if (rx === null) {
            return false
        }
        const matches = rx.test(String(overrideValue))
        return operator === 'regex' ? matches : !matches
    }

    if (operator === 'gt' || operator === 'gte' || operator === 'lt' || operator === 'lte') {
        return compareNumeric(value, overrideValue, operator)
    }

    return false
}

function matchExact(value: PropertyFilterLeaf['value'], overrideValue: string | number | boolean): boolean {
    if (isTruthyOrFalsyValue(value)) {
        const truthy = isTrueValue(value)
        return String(overrideValue).toLowerCase() === String(truthy).toLowerCase()
    }
    if (Array.isArray(value)) {
        const overrideStr = String(overrideValue).toLowerCase()
        return value.some((v) => String(v).toLowerCase() === overrideStr)
    }
    return String(value).toLowerCase() === String(overrideValue).toLowerCase()
}

function isTruthyOrFalsyValue(v: unknown): boolean {
    if (v === true || v === false) {
        return true
    }
    const truthyOrFalsy = ['true', 'True', 'false', 'False']
    if (typeof v === 'string') {
        return truthyOrFalsy.includes(v)
    }
    if (Array.isArray(v) && v.length === 1) {
        const inner = v[0]
        if (inner === true || inner === false) {
            return true
        }
        if (typeof inner === 'string') {
            return truthyOrFalsy.includes(inner)
        }
    }
    return false
}

function isTrueValue(v: unknown): boolean {
    if (v === true) {
        return true
    }
    if (typeof v === 'string') {
        return v === 'true' || v === 'True'
    }
    if (Array.isArray(v) && v.length === 1) {
        return isTrueValue(v[0])
    }
    return false
}

function compareNumeric(
    value: PropertyFilterLeaf['value'],
    overrideValue: string | number | boolean,
    operator: 'gt' | 'gte' | 'lt' | 'lte'
): boolean {
    // Mirrors Python: try numeric parse of `value`; if numeric and override parses to
    // a number, compare numerically. Otherwise fall back to lexicographic string compare.
    const parsedValue = typeof value === 'number' ? value : parseFloat(String(value))
    if (Number.isFinite(parsedValue)) {
        const overrideNum = typeof overrideValue === 'number' ? overrideValue : parseFloat(String(overrideValue))
        if (Number.isFinite(overrideNum)) {
            return cmp(overrideNum, parsedValue, operator)
        }
    }
    return cmp(String(overrideValue), String(value), operator)
}

function cmp<T extends number | string>(lhs: T, rhs: T, operator: 'gt' | 'gte' | 'lt' | 'lte'): boolean {
    switch (operator) {
        case 'gt':
            return lhs > rhs
        case 'gte':
            return lhs >= rhs
        case 'lt':
            return lhs < rhs
        case 'lte':
            return lhs <= rhs
    }
}
