// PROTOTYPE (throwaway): page-level state shared by every card: timeframe, the message filter, the goal and its
// window, the Peek overlay, and the Replay Vision scanner.
import { createContext, useContext, useMemo, useState } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { GoalEvent, GoalWindow, MESSAGES, Message, Timeframe } from '../prototypeData'

export type PeekTab = 'overview' | 'logs' | 'flow' | 'audience' | 'code'

export interface PrototypeState {
    timeframe: Timeframe
    setTimeframe: (value: Timeframe) => void
    /** Ids of the messages the filter keeps. All of them by default. */
    selectedIds: Set<string>
    setSelectedIds: (ids: Set<string>) => void
    goal: GoalEvent
    setGoal: (value: GoalEvent) => void
    window: GoalWindow
    setWindow: (value: GoalWindow) => void
    scannerOn: boolean
    setScannerOn: (value: boolean) => void
    /** Messages that pass the filter. */
    visible: Message[]
    peek: { message: Message; tab: PeekTab } | null
    openPeek: (id: string, tab?: PeekTab) => void
    setPeekTab: (tab: PeekTab) => void
    closePeek: () => void
    duplicate: (message: Message) => void
}

const Context = createContext<PrototypeState | null>(null)

export function PrototypeStateProvider({ children }: { children: React.ReactNode }): JSX.Element {
    const [timeframe, setTimeframe] = useState<Timeframe>('7d')
    const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set(MESSAGES.map((m) => m.id)))
    const [goal, setGoal] = useState<GoalEvent>('user_activated')
    const [window, setWindow] = useState<GoalWindow>(7)
    const [scannerOn, setScannerOn] = useState(true)
    const [peekState, setPeekState] = useState<{ id: string; tab: PeekTab } | null>(null)

    const value = useMemo<PrototypeState>(() => {
        const peekMessage = peekState ? MESSAGES.find((m) => m.id === peekState.id) : undefined
        return {
            timeframe,
            setTimeframe,
            selectedIds,
            setSelectedIds,
            goal,
            setGoal,
            window,
            setWindow,
            scannerOn,
            setScannerOn,
            visible: MESSAGES.filter((m) => selectedIds.has(m.id)),
            peek: peekState && peekMessage ? { message: peekMessage, tab: peekState.tab } : null,
            openPeek: (id, tab = 'overview') => setPeekState({ id, tab }),
            setPeekTab: (tab) => setPeekState((current) => (current ? { ...current, tab } : current)),
            closePeek: () => setPeekState(null),
            duplicate: (message) =>
                lemonToast.success(`Duplicated “${message.name}” as a draft. It keeps the content, audience and goal.`),
        }
    }, [timeframe, selectedIds, goal, window, scannerOn, peekState])

    return <Context.Provider value={value}>{children}</Context.Provider>
}

export function usePrototypeState(): PrototypeState {
    const state = useContext(Context)
    if (!state) {
        throw new Error('usePrototypeState needs a PrototypeStateProvider')
    }
    return state
}
