import { isHogDate, isHogDateTime } from './objects'
import { dateStringToSeconds, toHogDate, toHogDateTime } from './stl/date'

/** Epoch seconds for a Hog datetime/date value, else null. A bare HogDate is UTC midnight. */
function temporalSeconds(value: any): number | null {
    if (isHogDateTime(value)) {
        return value.dt
    }
    if (isHogDate(value)) {
        return toHogDateTime(value).dt
    }
    return null
}

/**
 * What a failure says about the program, so a caller can decide what to do with it without reading
 * the message. `contract`: the bytecode asks for something this runtime does not have (a global, a
 * function, an arity, an opcode), so the same program fails on every input until one of them changes.
 * `data`: the program fits the runtime and a value did not fit the program, so another input may
 * pass. `limit`: a resource ceiling was hit.
 */
export type HogVMErrorKind = 'contract' | 'data' | 'limit'

export class HogVMException extends Error {
    kind: HogVMErrorKind

    constructor(message: string, kind: HogVMErrorKind = 'data', options?: { cause?: unknown }) {
        super(message, options)
        this.name = 'HogVMException'
        this.kind = kind
    }
}

export class UncaughtHogVMException extends HogVMException {
    type: any
    payload: any

    constructor(type: string, message: string, payload: any = null) {
        super(message, 'data')
        this.name = 'UncaughtHogVMException'
        this.type = type
        this.payload = payload
    }

    toString(): string {
        const msg = this.message.replaceAll("'", "\\'")
        return `${this.type}('${msg}')`
    }
}

/** Fixed cost per object in memory */
export const COST_PER_UNIT = 8

export function like(
    string: string,
    pattern: string,
    caseInsensitive = false,
    match?: (regex: string, value: string) => boolean
): boolean {
    pattern = String(pattern)
        .replaceAll(/[-/\\^$*+?.()|[\]{}]/g, '\\$&')
        .replaceAll('%', '.*')
        .replaceAll('_', '.')
    if (match) {
        return match((caseInsensitive ? '(?i)' : '') + pattern, string)
    }
    return new RegExp(pattern, caseInsensitive ? 'i' : undefined).test(string)
}
export function getNestedValue(obj: any, chain: any[], nullish = false): any {
    if (typeof obj === 'object' && obj !== null) {
        for (const key of chain) {
            if ((nullish && obj === null) || typeof obj === 'function') {
                return null
            }
            // if obj is a map
            if (obj instanceof Map) {
                obj = obj.get(key) ?? null
            } else if (typeof key === 'number') {
                if (key == 0) {
                    throw new Error(`Hog arrays start from index 1`)
                } else if (key > 0) {
                    obj = obj[key - 1] ?? null
                } else {
                    obj = obj[obj.length + key] ?? null
                }
            } else {
                obj = Object.prototype.hasOwnProperty.call(obj, key) ? (obj[key] ?? null) : null
            }
        }
        return obj
    }
    return null
}
export function setNestedValue(obj: any, chain: any[], value: any): void {
    if (typeof obj !== 'object' || obj === null) {
        throw new Error(`Can not set ${chain} on non-object: ${typeof obj}`)
    }
    for (let i = 0; i < chain.length - 1; i++) {
        const key = chain[i]
        if (obj instanceof Map) {
            obj = obj.get(key) ?? null
        } else if (Array.isArray(obj) && typeof key === 'number') {
            if (key <= 0) {
                throw new Error(`Hog arrays start from index 1`)
            }
            obj = obj[key - 1]
        } else {
            throw new Error(`Can not get ${chain} on element of type ${typeof obj}`)
        }
    }
    const lastKey = chain[chain.length - 1]
    if (obj instanceof Map) {
        obj.set(lastKey, value)
    } else if (Array.isArray(obj) && typeof lastKey === 'number') {
        if (lastKey <= 0) {
            throw new Error(`Hog arrays start from index 1`)
        }
        obj[lastKey - 1] = value
    } else {
        throw new Error(`Can not set ${chain} on element of type ${typeof obj}`)
    }
}

const isSavedDateTime = (x: Record<string, any>): boolean =>
    Object.hasOwn(x, '__hogDateTime__') &&
    !!x.__hogDateTime__ &&
    typeof x.dt === 'number' &&
    (x.zone === undefined || typeof x.zone === 'string')

const isSavedDate = (x: Record<string, any>): boolean =>
    Object.hasOwn(x, '__hogDate__') && !!x.__hogDate__ && [x.year, x.month, x.day].every(Number.isInteger)

// Recursively convert objects to maps
export function convertJSToHog(x: any, found?: Map<any, any>, restore?: (x: Record<string, any>) => unknown): any {
    if (!found) {
        found = new Map()
    }
    if (found.has(x)) {
        return found.get(x)
    }
    if (Array.isArray(x)) {
        const obj: any[] = []
        found.set(x, obj)
        x.forEach((v) => obj.push(convertJSToHog(v, found, restore)))
        found.delete(x)
        return obj
    } else if (typeof x === 'object' && x !== null) {
        if (isSavedDateTime(x)) {
            return toHogDateTime(x.dt, x.zone)
        } else if (isSavedDate(x)) {
            return toHogDate(x.year, x.month, x.day)
        }
        const restored = restore?.(x)
        if (restored) {
            return restored
        }
        const map = new Map()
        found.set(x, map)
        for (const key of Object.keys(x)) {
            map.set(key, convertJSToHog(x[key], found, restore))
        }
        found.delete(x)
        return map
    } else if (typeof x === 'function') {
        return null
    }
    return x
}

function setDataProperty(obj: Record<string, any>, key: unknown, value: any): void {
    const name = String(key)
    if (name !== '__proto__') {
        obj[name] = value
    }
}

export function convertHogToJS(x: any, found?: Map<any, any>, isFunction?: (holder: object) => boolean): any {
    if (!found) {
        found = new Map()
    }
    const keeps = (key: unknown): boolean => String(key) !== '__hogClosure__' || !isFunction || isFunction(x)
    if (found.has(x)) {
        return found.get(x)
    }
    if (x instanceof Map) {
        const obj: Record<string, any> = {}
        found.set(x, obj)
        x.forEach((value, key) => keeps(key) && setDataProperty(obj, key, convertHogToJS(value, found, isFunction)))
        found.delete(x)
        return obj
    } else if (typeof x === 'object' && Array.isArray(x)) {
        const obj: any[] = []
        found.set(x, obj)
        x.forEach((v) => obj.push(convertHogToJS(v, found, isFunction)))
        found.delete(x)
        return obj
    } else if (typeof x === 'object' && x !== null) {
        const obj: Record<string, any> = {}
        found.set(x, obj)
        for (const key of Object.keys(x).filter(keeps)) {
            setDataProperty(obj, key, convertHogToJS(x[key], found, isFunction))
        }
        found.delete(x)
        return obj
    }
    return x
}

export function calculateCost(object: any, marked: Set<any> | undefined = undefined): any {
    if (!marked) {
        marked = new Set()
    }
    if (typeof object === 'object' && object !== null) {
        if (marked.has(object)) {
            return COST_PER_UNIT
        }
        marked.add(object)
        try {
            if (object instanceof Map) {
                return (
                    COST_PER_UNIT +
                    Array.from(object.keys()).reduce(
                        (acc, key) => acc + calculateCost(key, marked) + calculateCost(object.get(key), marked),
                        0
                    )
                )
            } else if (Array.isArray(object)) {
                return COST_PER_UNIT + object.reduce((acc, val) => acc + calculateCost(val, marked), 0)
            }
            return (
                COST_PER_UNIT +
                Object.keys(object).reduce(
                    (acc, key) => acc + calculateCost(key, marked) + calculateCost(object[key], marked),
                    0
                )
            )
        } finally {
            marked.delete(object)
        }
    } else if (typeof object === 'string') {
        return COST_PER_UNIT + object.length
    }
    return COST_PER_UNIT
}

export function unifyComparisonTypes(left: any, right: any): [any, any] {
    // Two temporal values order by epoch seconds (matching ClickHouse and the Rust VM). Without this they
    // stay as objects and `object > object` coerces to "[object Object]", which is always false — silently
    // breaking realtime `is date after`/`is date before` filters.
    const leftSeconds = temporalSeconds(left)
    const rightSeconds = temporalSeconds(right)
    if (leftSeconds !== null && rightSeconds !== null) {
        return [leftSeconds, rightSeconds]
    }
    // A bare-field SQL comparison like `timestamp > toDateTime(...)` puts a plain date-like string
    // (e.g. the filter globals' ISO `timestamp`) against a HogDateTime/HogDate object. Parse the
    // string the same way `toDateTime` would rather than falling through to the generic branches
    // below, where `object > string` stays unordered and silently evaluates to false.
    if (leftSeconds !== null && typeof right === 'string') {
        const rightSecondsFromString = dateStringToSeconds(right)
        if (rightSecondsFromString !== null) {
            return [leftSeconds, rightSecondsFromString]
        }
    }
    if (rightSeconds !== null && typeof left === 'string') {
        const leftSecondsFromString = dateStringToSeconds(left)
        if (leftSecondsFromString !== null) {
            return [leftSecondsFromString, rightSeconds]
        }
    }
    if (typeof left === 'number' && typeof right === 'string') {
        return [left, Number(right)]
    }
    if (typeof left === 'string' && typeof right === 'number') {
        return [Number(left), right]
    }
    if (typeof left === 'boolean' && typeof right === 'string') {
        return [left, right === 'true']
    }
    if (typeof left === 'string' && typeof right === 'boolean') {
        return [left === 'true', right]
    }
    if (typeof left === 'boolean' && typeof right === 'number') {
        return [left ? 1 : 0, right]
    }
    if (typeof left === 'number' && typeof right === 'boolean') {
        return [left, right ? 1 : 0]
    }
    return [left, right]
}
