import type { TurnWork } from './runLog'

export interface CachedTurn {
    work: TurnWork
    startedAt?: string
    finishedAt?: string
    settle: boolean
    open?: boolean
}

const turns = new Map<string, CachedTurn>()

export function rememberLiveTurn(thread: string, work: TurnWork, startedAt: string | undefined, open: boolean): void {
    turns.set(thread, { work, startedAt, settle: true, open })
}

export function peekTurn(thread: string): CachedTurn | undefined {
    return turns.get(thread)
}

export function markTurnSettled(thread: string): void {
    const turn = turns.get(thread)
    if (turn?.settle) {
        turns.set(thread, { ...turn, settle: false })
    }
}

export function rememberTurn(thread: string, turn: Omit<CachedTurn, 'settle'>): void {
    turns.set(thread, { ...turn, settle: false })
}
