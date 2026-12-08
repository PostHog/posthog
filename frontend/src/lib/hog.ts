import * as crypto from 'crypto'
import { RE2JS } from 're2js'

import {
    ExecOptions,
    ExecResult,
    HogQLPrinter,
    VMState,
    ASTNode,
    convertHogToJS,
    exec as hogExec,
    execAsync as hogExecAsync,
} from '@posthog/hogvm'

export { convertHogToJS }

import { performQuery } from '~/queries/query'
import { setLatestVersionsOnQuery } from '~/queries/schema/query-versions'
import { HogQLQuery, NodeKind } from '~/queries/schema/schema-general'

const external = {
    crypto, // TODO: switch to webcrypto and polyfill on the node side
    regex: {
        match: (regex: string, value: string): boolean => compileRegex(regex).matcher(value).find(),
        extract: (regex: string, value: string): string => {
            const matcher = compileRegex(regex).matcher(value)
            if (!matcher.find()) {
                return ''
            }
            return matcher.groupCount() > 0 ? (matcher.group(1) ?? '') : (matcher.group(0) ?? '')
        },
    },
}

export function execHog(code: any[] | VMState, options?: ExecOptions): ExecResult {
    return hogExec(code, {
        external,
        ...options,
    })
}

export function execHogAsync(code: any[] | VMState, options?: ExecOptions): Promise<ExecResult> {
    return hogExecAsync(code, {
        external,
        ...options,
        asyncFunctions: {
            sleep: (seconds: number) => {
                return new Promise((resolve) => setTimeout(resolve, seconds * 1000))
            },
            run: async (queryInput: string | Record<string, any>) => {
                const queryNode: HogQLQuery = setLatestVersionsOnQuery(
                    {
                        kind: NodeKind.HogQLQuery,
                        query:
                            typeof queryInput === 'object'
                                ? new HogQLPrinter(false).print(queryInput as ASTNode)
                                : queryInput,
                    },
                    { recursion: false }
                )
                const response = await performQuery(queryNode)
                return { results: response.results, columns: response.columns }
            },
            fetch: () => {
                throw new Error('fetch is disabled in the browser')
            },
            posthogCapture: () => {
                throw new Error('posthogCapture is not yet supported here')
            },
            ...options?.asyncFunctions,
        },
    })
}

// RE2JS expands every counted repeat into copies before it matches and has no size cap of its own, so a short
// pattern such as `((a{1000}){1000}){1000}` runs the tab out of memory during compile. Compile time grows with the
// expanded size, and this cap keeps one compile to a few milliseconds.
const MAX_EXPANDED_REGEX_SIZE = 10_000

/**
 * An upper bound on how many units RE2JS expands a pattern to. Character classes count as one unit and are skipped
 * at the first unescaped `]`, which never ends later than the real class does, so no repeat inside a pattern can
 * escape the count.
 */
export function expandedRegexSize(pattern: string): number {
    // Each level holds the size of an open group so far and the size of the last unit a repeat would apply to.
    const levels: { total: number; last: number }[] = [{ total: 0, last: 0 }]
    let i = 0
    while (i < pattern.length) {
        const level = levels[levels.length - 1]
        const char = pattern[i]
        if (char === '(') {
            levels.push({ total: 0, last: 0 })
            i++
            continue
        }
        if (char === ')' && levels.length > 1) {
            const group = levels.pop()!.total
            const parent = levels[levels.length - 1]
            parent.total += group
            parent.last = group
            i++
            continue
        }
        if (char === '{') {
            const repeat = /^\{(\d+)(?:,(\d*))?\}/.exec(pattern.slice(i, i + 32))
            if (repeat) {
                const min = Number(repeat[1])
                const max = repeat[2] === undefined ? min : repeat[2] === '' ? min + 1 : Number(repeat[2])
                const copies = Math.max(min, max, 1)
                level.total += level.last * (copies - 1)
                level.last *= copies
                if (level.total > MAX_EXPANDED_REGEX_SIZE) {
                    return level.total
                }
                i += repeat[0].length
                continue
            }
        }
        if (char === '|' || char === '*' || char === '+' || char === '?') {
            i++
            continue
        }
        if (char === '[') {
            let end = i + 1
            if (pattern[end] === '^') {
                end++
            }
            if (pattern[end] === ']') {
                end++
            }
            while (end < pattern.length && pattern[end] !== ']') {
                end += pattern[end] === '\\' ? 2 : 1
            }
            i = end + 1
        } else {
            i += char === '\\' ? 2 : 1
        }
        level.total += 1
        level.last = 1
    }
    return levels.reduce((sum, level) => sum + level.total, 0)
}

// A formatting rule matches the same pattern once per table cell.
const compiledRegexes = new Map<string, RE2JS>()
const MAX_COMPILED_REGEXES = 100

function compileRegex(regex: string): RE2JS {
    const cached = compiledRegexes.get(regex)
    if (cached) {
        return cached
    }
    const { regex: newRegex, insensitive, multiline, dotall } = gatherRegExModifiers(regex, 's')
    if (expandedRegexSize(newRegex) > MAX_EXPANDED_REGEX_SIZE) {
        throw new Error('Regular expression is too large')
    }
    const flags =
        (insensitive ? RE2JS.CASE_INSENSITIVE : 0) | (multiline ? RE2JS.MULTILINE : 0) | (dotall ? RE2JS.DOTALL : 0)
    const compiled = RE2JS.compile(newRegex, flags)
    if (compiledRegexes.size >= MAX_COMPILED_REGEXES) {
        compiledRegexes.clear()
    }
    compiledRegexes.set(regex, compiled)
    return compiled
}

function gatherRegExModifiers(
    regex: string,
    initialModifiers: string
): { regex: string; insensitive: boolean; multiline: boolean; dotall: boolean } {
    let insensitive = false
    let multiline = false
    let dotall = true // defaults to true on clickhouse

    function setModifier(modifier: string, negative: boolean): void {
        switch (modifier) {
            case 'i':
                insensitive = !negative
                break
            case 'm':
                multiline = !negative
                break
            case 's':
                dotall = !negative
                break
        }
    }
    // set defaults
    for (const modifier of initialModifiers.split('')) {
        setModifier(modifier, false)
    }
    regex = regex.replaceAll(/\(\?(-?)([ims]+)\)/g, (_, negative, modifiers) => {
        for (const modifier of modifiers.split('')) {
            setModifier(modifier, negative === '-')
        }
        return ''
    })
    return { regex, insensitive, multiline, dotall }
}
