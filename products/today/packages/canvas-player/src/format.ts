import type { NumberFormat } from './types'

const trim = (value: number): string => value.toFixed(1).replace(/\.0$/, '')

export function formatCompact(value: number): string {
    const abs = Math.abs(value)
    if (abs >= 999_950_000) {
        return `${trim(value / 1_000_000_000)}B`
    }
    if (abs >= 999_950) {
        return `${trim(value / 1_000_000)}M`
    }
    if (abs >= 1000) {
        return `${trim(value / 1000)}K`
    }
    return String(Math.round(value))
}

export function formatNumber(value: number, format: NumberFormat): string {
    switch (format) {
        case 'compact':
            return formatCompact(value)
        case 'grouped':
            return Math.round(value).toLocaleString('en-US')
        case 'percent':
            return `${Math.round(value)}%`
    }
}
