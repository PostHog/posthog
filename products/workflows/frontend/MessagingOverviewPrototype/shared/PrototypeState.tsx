// PROTOTYPE (throwaway): page-level state shared by every card in a variant: timeframe, filters, goal,
// the open message, and the Replay Vision scanner.
import { createContext, useContext, useMemo, useState } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { ChannelFilter, GoalEvent, MESSAGES, Message, SourceFilter, Timeframe, matchesFilters } from '../prototypeData'

export interface PrototypeState {
    timeframe: Timeframe
    setTimeframe: (value: Timeframe) => void
    channel: ChannelFilter
    setChannel: (value: ChannelFilter) => void
    source: SourceFilter
    setSource: (value: SourceFilter) => void
    goal: GoalEvent
    setGoal: (value: GoalEvent) => void
    selectedId: string | null
    select: (id: string | null) => void
    scannerOn: boolean
    setScannerOn: (value: boolean) => void
    /** Messages that pass the channel and source filters. */
    visible: Message[]
    selected: Message | null
    createSimilar: (message: Message) => void
}

const Context = createContext<PrototypeState | null>(null)

export function PrototypeStateProvider({
    children,
    initialSelectedId = null,
}: {
    children: React.ReactNode
    initialSelectedId?: string | null
}): JSX.Element {
    const [timeframe, setTimeframe] = useState<Timeframe>('7d')
    const [channel, setChannel] = useState<ChannelFilter>('all')
    const [source, setSource] = useState<SourceFilter>('all')
    const [goal, setGoal] = useState<GoalEvent>('user_activated')
    const [selectedId, select] = useState<string | null>(initialSelectedId)
    const [scannerOn, setScannerOn] = useState(true)

    const value = useMemo<PrototypeState>(() => {
        const visible = MESSAGES.filter((m) => matchesFilters(m, channel, source))
        return {
            timeframe,
            setTimeframe,
            channel,
            setChannel,
            source,
            setSource,
            goal,
            setGoal,
            selectedId,
            select,
            scannerOn,
            setScannerOn,
            visible,
            selected: MESSAGES.find((m) => m.id === selectedId) ?? null,
            createSimilar: (message) =>
                lemonToast.success(`Draft created from “${message.name}”. It keeps the audience, layout and goal.`, {
                    button: { label: 'Open draft', action: () => select(message.id) },
                }),
        }
    }, [timeframe, channel, source, goal, selectedId, scannerOn])

    return <Context.Provider value={value}>{children}</Context.Provider>
}

export function usePrototypeState(): PrototypeState {
    const state = useContext(Context)
    if (!state) {
        throw new Error('usePrototypeState needs a PrototypeStateProvider')
    }
    return state
}
