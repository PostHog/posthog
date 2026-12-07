// Copies of the web trace page's formatters, which import `lib/` and so cannot be bundled into an MCP app.
// Sources: frontend/redesign/trace/components/formatStats.ts, frontend/redesign/shared/formatCost.ts,
// and humanFriendlyNumber / humanFriendlyDuration in frontend/src/lib/utils. Keep the strings in sync.
import type { TraceNodeStatsApi } from '../../frontend/generated/api.schemas'

function humanFriendlyNumber(value: number, maximumFractionDigits: number, minimumFractionDigits = 0): string {
    return value.toLocaleString('en-US', { maximumFractionDigits, minimumFractionDigits })
}

function humanFriendlyDuration(seconds: number): string {
    const days = Math.floor(seconds / 86400)
    const h = Math.floor((seconds % 86400) / 3600)
    const m = Math.floor((seconds % 3600) / 60)
    const s = Math.floor((seconds % 3600) % 60)
    const units =
        days > 0
            ? [`${days}d`, h > 0 ? `${h}h` : '']
            : [h > 0 ? `${h}h` : '', m > 0 ? `${m}m` : '', s > 0 ? `${s}s` : '']
    return units.filter(Boolean).slice(0, 2).join('\u00a0')
}

export function formatCostUsd(costUsd: number): string {
    if (costUsd === 0) {
        return '$0'
    }
    if (costUsd < 0.001) {
        return '<$0.001'
    }
    if (costUsd < 1) {
        return `$${costUsd.toFixed(4).replace(/0{1,2}$/, '')}`
    }
    return `$${humanFriendlyNumber(costUsd, 2, 2)}`
}

export function formatLatencyMs(latencyMs: number): string {
    const roundedMs = Math.round(latencyMs)
    if (roundedMs < 1000) {
        return `${roundedMs}ms`
    }
    // Rounds before picking a unit, so 59_996ms (~60s) renders as "1m", not "60s".
    const roundedSeconds = Math.round((roundedMs / 1000) * 100) / 100
    if (roundedSeconds < 60) {
        return `${humanFriendlyNumber(roundedSeconds, 2)}s`
    }
    return humanFriendlyDuration(roundedSeconds)
}

export function formatTokenCounts(inputTokens: number | null, outputTokens: number | null): string | null {
    const sides = [
        inputTokens !== null ? `${humanFriendlyNumber(inputTokens, 0)} in` : null,
        outputTokens !== null ? `${humanFriendlyNumber(outputTokens, 0)} out` : null,
    ].filter((side): side is string => side !== null)
    return sides.length > 0 ? sides.join(' · ') : null
}

export type StatKind = 'cost' | 'tokens' | 'latency' | 'cacheRead' | 'cacheWrite'

export interface StatPart {
    kind: StatKind
    text: string
}

function knownParts(parts: [StatKind, string | null][]): StatPart[] {
    return parts.flatMap(([kind, text]) => (text !== null ? [{ kind, text }] : []))
}

export function statParts(stats: TraceNodeStatsApi): StatPart[] {
    return knownParts([
        ['cost', stats.costUsd !== null ? formatCostUsd(stats.costUsd) : null],
        ['tokens', formatTokenCounts(stats.inputTokens, stats.outputTokens)],
        ['latency', stats.latencyMs !== null ? formatLatencyMs(stats.latencyMs) : null],
        ['cacheRead', stats.cacheReadTokens ? `${humanFriendlyNumber(stats.cacheReadTokens, 0)} cache read` : null],
        ['cacheWrite', stats.cacheWriteTokens ? `${humanFriendlyNumber(stats.cacheWriteTokens, 0)} cache write` : null],
    ])
}

export function compactStatParts(stats: TraceNodeStatsApi): StatPart[] {
    const knownTokens = [stats.inputTokens, stats.outputTokens].filter((count): count is number => count !== null)
    return knownParts([
        ['latency', stats.latencyMs !== null ? formatLatencyMs(stats.latencyMs) : null],
        [
            'tokens',
            knownTokens.length > 0
                ? `${humanFriendlyNumber(
                      knownTokens.reduce((a, b) => a + b, 0),
                      0
                  )} tok`
                : null,
        ],
    ])
}

/** The stats of a trace that were computed from only some of its steps. */
export function partialStatKinds({
    totalsPartial,
    costAndLatencyPartial,
}: {
    totalsPartial: boolean
    costAndLatencyPartial: boolean
}): StatKind[] {
    return [
        ...(totalsPartial ? (['tokens', 'cacheRead', 'cacheWrite'] as const) : []),
        ...(costAndLatencyPartial ? (['cost', 'latency'] as const) : []),
    ]
}
