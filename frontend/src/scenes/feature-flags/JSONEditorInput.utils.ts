import type { JsonType } from '~/types'

// Normalize a JSON number literal to `digits` + decimal exponent so two literals
// can be compared by exact decimal value (e.g. `1e2`, `100` and `100.0` are equal,
// while `1234567890123456789` and its rounded form `1234567890123456800` are not).
function normalizeDecimal(literal: string): string {
    const match = /^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(literal)
    if (!match) {
        return literal
    }
    const [, sign, integerPart, fractionPart = '', exponentPart] = match
    let digits = (integerPart + fractionPart).replace(/^0+/, '')
    if (!digits) {
        return '0'
    }
    let exponent = (exponentPart ? parseInt(exponentPart, 10) : 0) - fractionPart.length
    const trailingZeros = digits.match(/0+$/)?.[0].length ?? 0
    if (trailingZeros) {
        digits = digits.slice(0, -trailingZeros)
        exponent += trailingZeros
    }
    return `${sign}${digits}e${exponent}`
}

// `JSON.parse` stores every number as a double, so a literal whose exact decimal
// value differs from the double's shortest round-trip form (e.g. an integer ID
// above Number.MAX_SAFE_INTEGER) would be silently rounded by a parse/stringify
// round-trip. Scan number literals outside strings for that case.
function containsLossyNumber(json: string): boolean {
    let index = 0
    while (index < json.length) {
        const char = json[index]
        if (char === '"') {
            index++
            while (index < json.length && json[index] !== '"') {
                index += json[index] === '\\' ? 2 : 1
            }
            index++
            continue
        }
        if (char === '-' || (char >= '0' && char <= '9')) {
            const match = /^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(json.slice(index))
            if (match) {
                const literal = match[0]
                if (normalizeDecimal(literal) !== normalizeDecimal(String(Number(literal)))) {
                    return true
                }
                index += literal.length
                continue
            }
        }
        index++
    }
    return false
}

// Pretty-print objects and JSON-string values (objects/arrays) with 2-space indentation so payloads
// are readable. Bare strings, numbers, and partial/invalid input are passed through untouched so the
// editor never fights the user mid-typing. Input containing a number that a double cannot represent
// exactly is also passed through untouched, so formatting never changes the saved payload value.
export function formatJSON(value: JsonType): string {
    if (typeof value === 'object') {
        // Includes `null` -> 'null', matching the prior rendering for null payloads
        return JSON.stringify(value, null, 2)
    }
    const str = value?.toString() || ''
    if (containsLossyNumber(str)) {
        return str
    }
    try {
        const parsed = JSON.parse(str)
        if (parsed !== null && typeof parsed === 'object') {
            return JSON.stringify(parsed, null, 2)
        }
    } catch {
        // Not valid JSON (e.g. still being typed) — leave it as-is
    }
    return str
}
