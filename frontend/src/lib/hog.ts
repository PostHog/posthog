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
            // Not cached, because a compiled pattern keeps the buffers of its last capture.
            const matcher = compileRegex(regex, false).matcher(value)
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
 * An upper bound on how many units RE2JS expands a pattern to. A group counts two units for its capture even when
 * it is empty, and a character class counts its source length, because RE2JS parses and sorts every range in it.
 * A class is skipped at the first unescaped `]`, which never ends later than the real class does, so no repeat
 * inside a pattern can escape the count.
 */
export function expandedRegexSize(pattern: string): number {
    if (pattern.length > MAX_EXPANDED_REGEX_SIZE) {
        return pattern.length
    }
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
            const group = levels.pop()!.total + 2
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
            level.total += end + 1 - i
            level.last = end + 1 - i
            i = end + 1
            continue
        }
        i += char === '\\' ? 2 : 1
        level.total += 1
        level.last = 1
    }
    return levels.reduce((sum, level) => sum + level.total + 2, -2)
}

// A formatting rule matches the same pattern once per table cell. Entries are evicted least recently used first, so
// the patterns of one table stay cached across its cells. The size budget bounds memory, because a compiled pattern
// near the size limit holds about a megabyte, and the count bounds patterns that cost nothing to compile.
const compiledRegexes = new Map<string, { compiled: RE2JS; size: number }>()
const MAX_CACHED_REGEX_SIZE = 10 * MAX_EXPANDED_REGEX_SIZE
const MAX_CACHED_REGEXES = 100
let cachedRegexSize = 0

function compileRegex(regex: string, cache = true): RE2JS {
    // Checked on the raw pattern, so modifier groups that compile to nothing cannot pad it.
    if (regex.length > MAX_EXPANDED_REGEX_SIZE) {
        throw new Error('Regular expression is too large')
    }
    const { regex: newRegex, insensitive, multiline, dotall } = gatherRegExModifiers(regex, 's')
    const flags =
        (insensitive ? RE2JS.CASE_INSENSITIVE : 0) | (multiline ? RE2JS.MULTILINE : 0) | (dotall ? RE2JS.DOTALL : 0)
    const key = `${flags}:${newRegex}`
    const cached = cache ? compiledRegexes.get(key) : undefined
    if (cached) {
        compiledRegexes.delete(key)
        compiledRegexes.set(key, cached)
        return cached.compiled
    }
    const size = Math.max(expandedRegexSize(newRegex), 1)
    if (size > MAX_EXPANDED_REGEX_SIZE) {
        throw new Error('Regular expression is too large')
    }
    const compiled = RE2JS.compile(newRegex, flags)
    if (!cache) {
        return compiled
    }
    for (const [oldestKey, oldest] of compiledRegexes) {
        if (compiledRegexes.size < MAX_CACHED_REGEXES && cachedRegexSize + size <= MAX_CACHED_REGEX_SIZE) {
            break
        }
        compiledRegexes.delete(oldestKey)
        cachedRegexSize -= oldest.size
    }
    compiledRegexes.set(key, { compiled, size })
    cachedRegexSize += size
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
