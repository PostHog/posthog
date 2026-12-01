import { isDeepStrictEqual } from 'node:util'
import { Counter } from 'prom-client'

import { logger } from '~/common/utils/logger'

import { instrumentFn } from '../../common/tracing/tracing-utils'

const DEFAULT_TIMEOUT_MS = 2000
const mismatchWarningLogged = new Set<string>()

export const MIRROR_FEATURES = [
    'hog-flow-duplicate-observer',
    'hog-function-rate-limiter',
    'hog-masker',
    'hog-flow-rate-limiter',
    'hog-watcher',
] as const

export type MirrorFeature = (typeof MIRROR_FEATURES)[number]

export type MirrorLabel = `${MirrorFeature}.${string}`

type Store = 'redis' | 'valkey'

const mirrorOperationsTotal = new Counter({
    name: 'cdp_valkey_mirror_operations_total',
    help: 'CDP Redis/Valkey dual-store operations by operation, read source and outcome.',
    labelNames: ['operation', 'source', 'outcome'],
})

let valkeyReadFeatures: ReadonlySet<MirrorFeature> = new Set()

export function parseValkeyReadFeatures(raw: string): Set<MirrorFeature> {
    const names = raw
        .split(',')
        .map((name) => name.trim())
        .filter(Boolean)

    if (names.includes('*')) {
        return new Set(MIRROR_FEATURES)
    }

    const unknown = names.filter((name) => !(MIRROR_FEATURES as readonly string[]).includes(name))
    if (unknown.length > 0) {
        throw new Error(
            `CDP_VALKEY_READ_FEATURES contains unknown feature(s): ${unknown.join(', ')}. Known features: ${MIRROR_FEATURES.join(', ')}`
        )
    }

    return new Set(names as MirrorFeature[])
}

export function configureValkeyReads(raw: string): void {
    valkeyReadFeatures = parseValkeyReadFeatures(raw)
    logger.info(
        '🪞',
        `[dual-store] reading from valkey: ${valkeyReadFeatures.size > 0 ? [...valkeyReadFeatures].join(', ') : '<none, all reads from redis>'}`
    )
}

export function readSourceFor(label: MirrorLabel): Store {
    const feature = label.split('.')[0] as MirrorFeature
    return valkeyReadFeatures.has(feature) ? 'valkey' : 'redis'
}

type SecondaryOutcome<T> = { status: 'completed'; value: T } | { status: 'failed' }

async function runSecondary<T>(
    label: MirrorLabel,
    source: Store,
    call: () => Promise<T>,
    timeoutMs: number
): Promise<SecondaryOutcome<T>> {
    return instrumentFn({ key: `cdp.mirror.${label}`, sendException: false }, async () => {
        let timeoutId: NodeJS.Timeout | undefined
        try {
            const value = await Promise.race([
                call(),
                new Promise<never>((_, reject) => {
                    timeoutId = setTimeout(
                        () => reject(new Error(`secondary call timed out after ${timeoutMs}ms`)),
                        timeoutMs
                    )
                }),
            ])
            return { status: 'completed', value } as const
        } catch (err) {
            mirrorOperationsTotal.labels({ operation: label, source, outcome: 'failed' }).inc()
            logger.warn('🪞', `[mirror:${label}] secondary store failed`, { err: String(err) })
            return { status: 'failed' } as const
        } finally {
            if (timeoutId) {
                clearTimeout(timeoutId)
            }
        }
    })
}

function order<T>(
    label: MirrorLabel,
    redisCall: () => Promise<T>,
    valkeyCall: () => Promise<T>
): { source: Store; primary: () => Promise<T>; secondary: () => Promise<T> } {
    const source = readSourceFor(label)
    return source === 'valkey'
        ? { source, primary: valkeyCall, secondary: redisCall }
        : { source, primary: redisCall, secondary: valkeyCall }
}

export async function dualRead<T>(
    label: MirrorLabel,
    redisCall: () => Promise<T>,
    valkeyCall: () => Promise<T>,
    isEquivalent: (primary: T, secondary: T) => boolean = isDeepStrictEqual,
    timeoutMs: number = DEFAULT_TIMEOUT_MS
): Promise<T> {
    const { source, primary, secondary } = order(label, redisCall, valkeyCall)

    const primaryPromise = primary()
    const secondaryPromise = runSecondary(label, source, secondary, timeoutMs)
    const [primaryResult, secondaryResult] = await Promise.all([primaryPromise, secondaryPromise])

    if (secondaryResult.status === 'completed') {
        let outcome: 'matched' | 'mismatched'
        try {
            outcome = isEquivalent(primaryResult, secondaryResult.value) ? 'matched' : 'mismatched'
        } catch (err) {
            outcome = 'mismatched'
            logger.warn('🪞', `[mirror:${label}] comparison threw`, { err: String(err) })
        }
        mirrorOperationsTotal.labels({ operation: label, source, outcome }).inc()
        if (outcome === 'mismatched' && !mismatchWarningLogged.has(label)) {
            mismatchWarningLogged.add(label)
            logger.warn('🪞', `[mirror:${label}] result mismatch`)
        }
    }

    return primaryResult
}

export async function dualWrite(
    label: MirrorLabel,
    redisCall: () => Promise<unknown>,
    valkeyCall: () => Promise<unknown>,
    timeoutMs: number = DEFAULT_TIMEOUT_MS
): Promise<void> {
    const { source, primary, secondary } = order(label, redisCall, valkeyCall)

    const [, secondaryResult] = await Promise.all([primary(), runSecondary(label, source, secondary, timeoutMs)])

    if (secondaryResult.status === 'completed') {
        mirrorOperationsTotal.labels({ operation: label, source, outcome: 'completed' }).inc()
    }
}
