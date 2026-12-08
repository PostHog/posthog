import crypto from 'crypto'
import { Counter } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { logger } from '~/common/utils/logger'

import { HogConfigurationError } from './hog-error-classification'

/**
 * Checks that Hog bytecode was compiled by Django for the team that runs it.
 *
 * Django writes an HMAC beside every `bytecode` value it compiles, under `bytecode_sig`
 * (posthog/hogql/compiler/bytecode_signing.py). The canonical form here has to match that module byte
 * for byte; posthog/hogql/compiler/test/bytecode_signing_vectors.json pins both sides.
 */

export type HogBytecodeSignatureMode = 'off' | 'metric' | 'enforce'

/** A team id, or the template scope for function templates, which belong to no team. */
export type BytecodeScope = number | 'template'

export type BytecodeSource =
    | 'hog_function'
    | 'hog_function_filters'
    | 'hog_function_inputs'
    | 'hog_function_masking'
    | 'hog_flow_filters'
    | 'hog_flow_conversion_goal'
    | 'hog_flow_delay'
    | 'hog_flow_masking'
    | 'hog_function_template'
    | 'log_transformation'
    | 'log_transformation_inputs'
    | 'hog_transformation'

export type BytecodeCheckResult = 'valid' | 'missing' | 'invalid' | 'malformed' | 'no_key'

export type SignedBytecode = {
    scope: BytecodeScope
    /** What runs. */
    bytecode: unknown
    /** The `bytecode_sig` stored beside the signed value. */
    signature: unknown
    /** The value the signature covers, when `bytecode` is one program inside it, as in an input's bytecode. */
    signed?: unknown
    source: BytecodeSource
    /** The function or workflow id, for the log line. */
    id?: string
}

// A configuration error, so a refused event is not parked as our own failure and replayed into the same refusal.
export class HogBytecodeSignatureError extends HogConfigurationError {
    constructor(
        public readonly result: Exclude<BytecodeCheckResult, 'valid'>,
        scope?: BytecodeScope
    ) {
        super(
            scope === 'template'
                ? `Refused to run template code without a valid signature (${result}).`
                : `Refused to run code without a valid signature (${result}). Saving it again recompiles it and signs it.`
        )
        this.name = 'HogBytecodeSignatureError'
    }
}

const SIGNATURE_VERSION = 'v1'
const LOG_INTERVAL_MS = 60_000
const MAX_LOG_KEYS = 10_000

export const hogBytecodeSignatureChecks = new Counter({
    name: 'hog_bytecode_signature_check_total',
    help: 'Signature checks of Hog bytecode before it runs, by result and where the bytecode came from.',
    labelNames: ['result', 'source', 'mode'],
})

type SignatureConfig = { mode: HogBytecodeSignatureMode; keys: string[] }

let config: SignatureConfig | undefined

/** Unset means 'metric'. Any other value that is not a mode throws, so a mistyped 'enforce' cannot run as 'metric'. */
export function parseHogBytecodeSignatureMode(raw: string | undefined): HogBytecodeSignatureMode {
    const value = raw?.trim().toLowerCase()
    if (!value) {
        return 'metric'
    }
    if (value === 'off' || value === 'metric' || value === 'enforce') {
        return value
    }
    throw new Error(`Invalid CDP_HOG_BYTECODE_SIGNATURE_MODE "${raw}": expected off, metric or enforce`)
}

// Read when the module loads, so a process that can run Hog fails at startup on an invalid mode.
const configuredMode = parseHogBytecodeSignatureMode(defaultConfig.CDP_HOG_BYTECODE_SIGNATURE_MODE)

function getConfig(): SignatureConfig {
    if (!config) {
        setHogBytecodeSignatureConfig({
            mode: configuredMode,
            keys: defaultConfig.HOG_BYTECODE_SIGNING_KEYS,
        })
    }
    return config!
}

export function setHogBytecodeSignatureConfig(next: { mode: HogBytecodeSignatureMode; keys: string | string[] }): void {
    const keys = (Array.isArray(next.keys) ? next.keys : next.keys.split(',')).map((key) => key.trim()).filter(Boolean)
    config = { mode: next.mode, keys }
    verified = new WeakMap()
    programsIn = new WeakMap()
    if (next.mode !== 'off' && keys.length === 0) {
        // Checks still count as `no_key`, so a deployment missing its key shows up before anyone turns on enforce.
        logger.error(
            '🔏',
            `HOG_BYTECODE_SIGNING_KEYS is empty, so no Hog bytecode signature can be checked (mode ${next.mode})`
        )
    }
}

/** JSON with sorted keys and no whitespace. Throws on a value JSON cannot hold. */
export function canonicalJson(value: unknown): string {
    if (value === null) {
        return 'null'
    }
    switch (typeof value) {
        case 'boolean':
            return value ? 'true' : 'false'
        case 'number':
            if (!Number.isFinite(value)) {
                throw new Error('Bytecode cannot contain NaN or Infinity')
            }
            return JSON.stringify(value)
        case 'string':
            return JSON.stringify(value)
        case 'object':
            // Undefined is written as JSON.stringify writes it, so the result matches the stored JSON.
            if (Array.isArray(value)) {
                return `[${value.map((item) => (item === undefined ? 'null' : canonicalJson(item))).join(',')}]`
            }
            return `{${Object.keys(value as object)
                .filter((key) => (value as Record<string, unknown>)[key] !== undefined)
                .sort()
                .map((key) => `${JSON.stringify(key)}:${canonicalJson((value as Record<string, unknown>)[key])}`)
                .join(',')}}`
        default:
            throw new Error(`Cannot sign a value of type ${typeof value}`)
    }
}

function digest(key: string, scope: BytecodeScope, canonical: string): Buffer {
    return crypto.createHmac('sha256', key).update(`${SIGNATURE_VERSION}:${scope}:${canonical}`, 'utf8').digest()
}

/** Signs as Django does. Django is the only signer in production; this exists for tests and fixtures. */
export function signBytecode(scope: BytecodeScope, bytecode: unknown, key: string): string {
    return `${SIGNATURE_VERSION}.${digest(key, scope, canonicalJson(bytecode)).toString('base64url')}`
}

function verifySignature(
    scope: BytecodeScope,
    value: unknown,
    signature: unknown,
    keys: string[]
): BytecodeCheckResult {
    if (signature === undefined || signature === null || signature === '') {
        return 'missing'
    }
    if (typeof signature !== 'string' || !signature.startsWith(`${SIGNATURE_VERSION}.`)) {
        return 'malformed'
    }
    let canonical: string
    try {
        canonical = canonicalJson(value)
    } catch {
        return 'malformed'
    }
    const given = Buffer.from(signature.slice(SIGNATURE_VERSION.length + 1), 'base64url')
    for (const key of keys) {
        const expected = digest(key, scope, canonical)
        if (given.length === expected.length && crypto.timingSafeEqual(given, expected)) {
            return 'valid'
        }
    }
    return 'invalid'
}

// Functions and workflows stay cached in memory, so the same bytecode object is checked on every
// event. Remembering the outcome per object keeps the HMAC off the hot path.
let verified = new WeakMap<object, Map<string, BytecodeCheckResult>>()

function cachedVerify(scope: BytecodeScope, value: unknown, signature: unknown, keys: string[]): BytecodeCheckResult {
    if (typeof value !== 'object' || value === null || typeof signature !== 'string') {
        return verifySignature(scope, value, signature, keys)
    }
    const cacheKey = `${scope}|${signature}`
    let results = verified.get(value)
    const cached = results?.get(cacheKey)
    if (cached) {
        return cached
    }
    const result = verifySignature(scope, value, signature, keys)
    if (!results) {
        results = new Map()
        verified.set(value, results)
    }
    results.set(cacheKey, result)
    return result
}

// Every object inside a signed input tree, collected once per tree, since the tree is checked for each program in it.
let programsIn = new WeakMap<object, WeakSet<object>>()

function contains(container: unknown, target: unknown): boolean {
    if (container === target) {
        return true
    }
    if (typeof container !== 'object' || container === null || typeof target !== 'object' || target === null) {
        return false
    }
    let nodes = programsIn.get(container)
    if (!nodes) {
        nodes = new WeakSet()
        const pending: unknown[] = [container]
        while (pending.length > 0) {
            const node = pending.pop()
            if (typeof node === 'object' && node !== null && !nodes.has(node)) {
                nodes.add(node)
                // One at a time: spreading a list input with a few hundred thousand items overflows the call stack.
                for (const child of Array.isArray(node) ? node : Object.values(node)) {
                    pending.push(child)
                }
            }
        }
        programsIn.set(container, nodes)
    }
    return nodes.has(target)
}

// Oldest first: a key is deleted before it is set again, so expired entries sit at the front.
const lastLogged = new Map<string, number>()

function logFailure(input: SignedBytecode, result: BytecodeCheckResult, mode: HogBytecodeSignatureMode): void {
    const key = `${input.source}|${input.scope}|${input.id ?? ''}|${result}`
    const now = Date.now()
    if ((lastLogged.get(key) ?? 0) > now - LOG_INTERVAL_MS) {
        return
    }
    for (const [loggedKey, loggedAt] of lastLogged) {
        if (loggedAt > now - LOG_INTERVAL_MS) {
            break
        }
        lastLogged.delete(loggedKey)
    }
    // Still full: the counter has every failure, and the log would only repeat it.
    if (lastLogged.size >= MAX_LOG_KEYS) {
        return
    }
    lastLogged.delete(key)
    lastLogged.set(key, now)
    logger.warn('🔏', 'Hog bytecode without a valid signature', {
        team_id: input.scope === 'template' ? null : input.scope,
        scope: input.scope,
        source: input.source,
        id: input.id,
        result,
        refused: mode === 'enforce',
    })
}

/**
 * Checks the signature of bytecode about to run. Counts every check, logs failures at warn (at most once a
 * minute per function, source and result), and returns an error only in enforce mode.
 */
export function verifyBytecode(input: SignedBytecode): HogBytecodeSignatureError | undefined {
    const { mode, keys } = getConfig()
    if (mode === 'off') {
        return undefined
    }
    let result: BytecodeCheckResult
    if (keys.length === 0) {
        result = 'no_key'
    } else if (input.signed !== undefined && !contains(input.signed, input.bytecode)) {
        result = 'invalid'
    } else {
        result = cachedVerify(input.scope, input.signed ?? input.bytecode, input.signature, keys)
    }
    hogBytecodeSignatureChecks.inc({ result, source: input.source, mode })
    if (result === 'valid') {
        return undefined
    }
    // The missing key was logged once when the config loaded, and every check would repeat it.
    if (result !== 'no_key') {
        logFailure(input, result, mode)
    }
    return mode === 'enforce' ? new HogBytecodeSignatureError(result, input.scope) : undefined
}
