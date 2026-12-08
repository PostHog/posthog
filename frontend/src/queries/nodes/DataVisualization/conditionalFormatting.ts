import posthog from 'posthog-js'

import type { execHog } from 'lib/hog'
import { lightenDarkenColor } from 'lib/utils/colors'

import { ConditionalFormattingRule } from '~/queries/schema/schema-general'

import { FORMATTING_FUNCTIONS, formattingRuleBytecode } from './conditionalFormattingBytecode'
import { convertTableValue } from './dataVisualizationLogic'
import { ColumnScalar } from './types'

const invalidFormattingRules = new WeakSet<ConditionalFormattingRule>()
const failedFormattingRules = new WeakSet<ConditionalFormattingRule>()
const limitFailures = new WeakMap<ConditionalFormattingRule, number>()
// A rule that hits the VM's time or memory ceiling usually hits it on every cell, and each try costs the
// whole budget. A few tries leave room for one oversized cell before the rule stops running.
const MAX_LIMIT_FAILURES = 3
const TIMEOUT_MS = 5
// Bounds what one run may build. The VM checks its time budget only between operations, so a single call such as
// `toString` of a list or `splitByString` of a long text would otherwise run unchecked on the main thread.
const MEMORY_LIMIT_BYTES = 1024 * 1024
const ruleBytecode = new WeakMap<ConditionalFormattingRule, unknown[] | null>()

function bytecodeFor(rule: ConditionalFormattingRule): unknown[] | null {
    if (!ruleBytecode.has(rule)) {
        ruleBytecode.set(rule, formattingRuleBytecode(rule))
    }
    return ruleBytecode.get(rule) ?? null
}

/**
 * Copies an object or list cell without `__proto__` and the VM's own `__hog*` markers. The VM passes a marked object
 * through unconverted and sets an own `__proto__` key as the prototype, so either one lets a cell hand a function
 * an object whose `length` and indexes the cell chose.
 */
function plainCellValue(value: unknown): unknown {
    if (Array.isArray(value)) {
        return value.map(plainCellValue)
    }
    if (typeof value !== 'object' || value === null) {
        return value
    }
    const copy: Record<string, unknown> = {}
    for (const [key, item] of Object.entries(value)) {
        if (key !== '__proto__' && !key.startsWith('__hog')) {
            copy[key] = plainCellValue(item)
        }
    }
    return copy
}

function countLimitFailure(rule: ConditionalFormattingRule): void {
    const failures = (limitFailures.get(rule) ?? 0) + 1
    limitFailures.set(rule, failures)
    if (failures >= MAX_LIMIT_FAILURES) {
        invalidFormattingRules.add(rule)
    }
}

function reportInvalidFormattingRule(
    rule: ConditionalFormattingRule,
    message: string,
    captureExceptions: boolean
): void {
    if (invalidFormattingRules.has(rule)) {
        return
    }
    invalidFormattingRules.add(rule)
    if (captureExceptions) {
        posthog.captureException(new Error(message))
    }
}

export function conditionalFormattingColor(
    rules: ConditionalFormattingRule[],
    execute: typeof execHog | undefined,
    columnName: string,
    columnType: ColumnScalar,
    value: unknown,
    isDarkModeOn: boolean,
    captureExceptions = true
): string | undefined {
    if (!execute) {
        return undefined
    }
    const conditionalFormattingMatches = rules
        .filter((n) => n.columnName === columnName && !invalidFormattingRules.has(n))
        .map((n) => {
            const bytecode = bytecodeFor(n)
            if (!bytecode) {
                reportInvalidFormattingRule(n, 'Unsupported conditional formatting rule', captureExceptions)
                return { rule: n, result: false }
            }
            const startedAt = performance.now()
            try {
                const result = execute(bytecode, {
                    globals: {
                        value: typeof value === 'string' ? convertTableValue(value, columnType) : plainCellValue(value),
                        input: plainCellValue(convertTableValue(n.input, columnType)),
                    },
                    functions: FORMATTING_FUNCTIONS,
                    maxAsyncSteps: 0,
                    timeout: TIMEOUT_MS,
                    memoryLimit: MEMORY_LIMIT_BYTES,
                })
                if (result.error) {
                    throw result.error
                }
                // A single slow call ends the run before the VM's next time check, so the run counts as over
                // budget here even though it returned a result.
                if (performance.now() - startedAt > TIMEOUT_MS) {
                    countLimitFailure(n)
                }
                return { rule: n, result: result.result }
            } catch (error) {
                if (
                    (error as { kind?: string } | undefined)?.kind === 'limit' ||
                    performance.now() - startedAt > TIMEOUT_MS
                ) {
                    countLimitFailure(n)
                }
                // A failure on one cell, such as text too long for replaceAll, leaves the rule on for the others.
                if (!failedFormattingRules.has(n)) {
                    failedFormattingRules.add(n)
                    if (captureExceptions) {
                        posthog.captureException(new Error('Conditional formatting rule failed on a cell'))
                    }
                }
                return { rule: n, result: false }
            }
        })
        .find((n) => Boolean(n.result))

    if (!conditionalFormattingMatches) {
        return undefined
    }

    const ruleColor = conditionalFormattingMatches.rule.color
    const colorMode = conditionalFormattingMatches.rule.colorMode ?? 'light'

    // If the color mode matches the current theme, use the color as it was saved
    if ((colorMode === 'dark' && isDarkModeOn) || (colorMode === 'light' && !isDarkModeOn)) {
        return ruleColor
    }

    // If the color mode is dark, but we're in light mode - then lighten the color
    if (colorMode === 'dark' && !isDarkModeOn) {
        return lightenDarkenColor(ruleColor, 30)
    }

    // If the color mode is light, but we're in dark mode - then darken the color
    return lightenDarkenColor(ruleColor, -30)
}
