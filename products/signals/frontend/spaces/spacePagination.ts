export interface NextPageOffsetParams {
    offset: number
    limit?: number
}

function resolvePositiveLimit(rawLimit: string | null, defaultLimit: number | undefined): number | undefined {
    const limit = rawLimit !== null ? Number(rawLimit) : defaultLimit
    if (limit !== undefined && Number.isFinite(limit) && limit > 0) {
        return limit
    }
    return defaultLimit
}

export function parseNextPageOffsetParams(
    next: string | null | undefined,
    options: { fallbackOffset: number; minOffsetExclusive?: number; defaultLimit?: number }
): NextPageOffsetParams | null {
    if (!next) {
        return null
    }
    try {
        const parsed = new URL(next, 'http://localhost')
        const rawOffset = parsed.searchParams.get('offset')
        const offset = rawOffset !== null ? Number(rawOffset) : options.fallbackOffset
        const belowMin = options.minOffsetExclusive !== undefined ? offset <= options.minOffsetExclusive : offset < 0
        if (!Number.isFinite(offset) || belowMin) {
            return null
        }
        const limit = resolvePositiveLimit(parsed.searchParams.get('limit'), options.defaultLimit)
        return limit !== undefined ? { offset, limit } : { offset }
    } catch {
        return null
    }
}
