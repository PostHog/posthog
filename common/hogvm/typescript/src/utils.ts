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
            if (nullish && obj === null) {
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

// Recursively convert objects to maps
export function convertJSToHog(x: any, found?: Map<any, any>): any {
    if (typeof x !== 'object' || x === null) {
        return x
    }
    if (!found) {
        found = new Map()
    } else if (found.has(x)) {
        return found.get(x)
    }
    if (Array.isArray(x)) {
        const obj: any[] = []
        found.set(x, obj)
        x.forEach((v) => obj.push(convertJSToHog(v, found)))
        found.delete(x)
        return obj
    }
    if (x.__hogDateTime__) {
        return toHogDateTime(x.dt, x.zone)
    } else if (x.__hogDate__) {
        return toHogDate(x.year, x.month, x.day)
    } else if (x.__hogClosure__ || x.__hogCallable__) {
        return x
    }
    const map = new Map()
    found.set(x, map)
    for (const key in x) {
        map.set(key, convertJSToHog(x[key], found))
    }
    found.delete(x)
    return map
}

export function convertHogToJS(x: any, found?: Map<any, any>): any {
    if (typeof x !== 'object' || x === null) {
        return x
    }
    if (!found) {
        found = new Map()
    } else if (found.has(x)) {
        return found.get(x)
    }
    if (x instanceof Map) {
        const obj: Record<string, any> = {}
        found.set(x, obj)
        x.forEach((value, key) => {
            obj[key] = convertHogToJS(value, found)
        })
        found.delete(x)
        return obj
    } else if (Array.isArray(x)) {
        const obj: any[] = []
        found.set(x, obj)
        x.forEach((v) => obj.push(convertHogToJS(v, found)))
        found.delete(x)
        return obj
    }
    if (x.__hogDateTime__ || x.__hogDate__ || x.__hogClosure__ || x.__hogCallable__) {
        return x
    }
    const obj: Record<string, any> = {}
    found.set(x, obj)
    for (const key in x) {
        obj[key] = convertHogToJS(x[key], found)
    }
    found.delete(x)
    return obj
}

export function calculateCost(object: any, marked?: Set<any>): number {
    if (typeof object === 'string') {
        return COST_PER_UNIT + object.length
    }
    if (typeof object !== 'object' || object === null) {
        return COST_PER_UNIT
    }
    if (!marked) {
        marked = new Set()
    } else if (marked.has(object)) {
        return COST_PER_UNIT
    }
    marked.add(object)
    let cost = COST_PER_UNIT
    try {
        if (object instanceof Map) {
            for (const [key, value] of object) {
                cost += calculateCost(key, marked) + calculateCost(value, marked)
            }
        } else if (Array.isArray(object)) {
            for (let i = 0; i < object.length; i++) {
                const value = object[i]
                // A hole in a sparse array holds no value and costs nothing.
                if (value !== undefined || i in object) {
                    cost += calculateCost(value, marked)
                }
            }
        } else {
            for (const key of Object.keys(object)) {
                cost += calculateCost(key, marked) + calculateCost(object[key], marked)
            }
        }
    } finally {
        marked.delete(object)
    }
    return cost
}

/**
 * `calculateCost` that keeps what it worked out. A kept cost is wrong once a value changes in place,
 * so the owner must call `clear` before any such change.
 */
export class CostCache {
    private costs = new WeakMap<object, number>()
    private used = false
    private path = new Set<object>()
    private cycleHits = 0

    costOf(value: any): number {
        if (typeof value === 'string') {
            return COST_PER_UNIT + value.length
        }
        if (typeof value !== 'object' || value === null) {
            return COST_PER_UNIT
        }
        if (this.path.has(value)) {
            this.cycleHits++
            return COST_PER_UNIT
        }
        const known = this.costs.get(value)
        if (known !== undefined) {
            return known
        }
        const cycleHitsBefore = this.cycleHits
        this.path.add(value)
        let cost = COST_PER_UNIT
        try {
            if (value instanceof Map) {
                for (const [key, item] of value) {
                    cost += this.costOf(key) + this.costOf(item)
                }
            } else if (Array.isArray(value)) {
                for (let i = 0; i < value.length; i++) {
                    const item = value[i]
                    if (item !== undefined || i in value) {
                        cost += this.costOf(item)
                    }
                }
            } else {
                for (const key of Object.keys(value)) {
                    cost += this.costOf(key) + this.costOf(value[key])
                }
            }
        } finally {
            this.path.delete(value)
        }
        // A walk that met one of its own ancestors got a figure that depends on where it started,
        // so only a walk that met none is worth keeping.
        if (this.cycleHits === cycleHitsBefore) {
            this.costs.set(value, cost)
            this.used = true
        }
        return cost
    }

    clear(): void {
        if (this.used) {
            this.costs = new WeakMap()
            this.used = false
        }
    }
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
