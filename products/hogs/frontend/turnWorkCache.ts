import type { TurnWork } from './runLog'

export interface CachedTurn {
    work: TurnWork
    startedAt?: string
    finishedAt?: string
    settle: boolean
    open?: boolean
    links?: Record<string, string>
    stopped?: boolean
    failed?: boolean
}

const MAX_TURNS = 50

const turns = new Map<string, CachedTurn>()

function store(key: string, turn: CachedTurn): void {
    turns.delete(key)
    turns.set(key, turn)
    for (const oldest of turns.keys()) {
        if (turns.size <= MAX_TURNS) {
            break
        }
        turns.delete(oldest)
    }
}

export function rememberLiveTurn(run: string, work: TurnWork, startedAt: string | undefined, open: boolean): void {
    store(run, { work, startedAt, settle: true, open })
}

export function peekTurn(key: string): CachedTurn | undefined {
    const turn = turns.get(key)
    if (turn) {
        store(key, turn)
    }
    return turn
}

export function markTurnSettled(key: string): void {
    const turn = turns.get(key)
    if (turn?.settle) {
        store(key, { ...turn, settle: false })
    }
}

export function rememberTurn(key: string, turn: Omit<CachedTurn, 'settle'>): void {
    store(key, { ...turn, settle: false })
}
