import type { RunStep, TurnWork, WorkItem } from './runLog'

export const EASE_OUT = [0.23, 1, 0.32, 1] as const
export const EASE_IN_OUT = [0.77, 0, 0.175, 1] as const
export const SETTLE_DELAY_S = 0.35
export const ROW_HEIGHT = 28

export type Row = { kind: 'thought'; id: string; text: string } | { kind: 'step'; id: string; step: RunStep }

export function visibleRows(work: TurnWork): Row[] {
    return work.items.flatMap((item: WorkItem): Row[] => {
        if (item.kind === 'thought') {
            return item.text.trim() ? [item] : []
        }
        const step = work.steps.get(item.id)
        return step && !step.internal ? [{ kind: 'step', id: item.id, step }] : []
    })
}

export function isRunning(step: RunStep): boolean {
    return step.status !== 'completed' && step.status !== 'failed' && step.status !== 'cancelled'
}

export function firstSentence(text: string): string {
    const flat = text.trim().replace(/\s+/g, ' ')
    const end = flat.search(/[.!?](\s|$)/)
    return end > 0 ? flat.slice(0, end + 1) : flat
}

export function lastSentence(text: string): string {
    const parts = text
        .trim()
        .replace(/\s+/g, ' ')
        .split(/(?<=[.!?])\s+/)
        .filter(Boolean)
    return parts.at(-1) ?? ''
}

export function formatDuration(ms: number): string {
    const seconds = Math.max(0, Math.round(ms / 1000))
    if (seconds < 60) {
        return `${seconds}s`
    }
    const minutes = Math.floor(seconds / 60)
    return seconds % 60 ? `${minutes}m ${seconds % 60}s` : `${minutes}m`
}

export function format(value: unknown): string {
    const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
    return text.length > 6000 ? text.slice(0, 6000) + '\n…' : text
}
