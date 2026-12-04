// PROTOTYPE (throwaway): the timeframe, channel, type and goal controls every variant shares.
import { IconTarget } from '@posthog/icons'
import { LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import {
    CHANNEL_OPTIONS,
    ChannelFilter,
    GOALS,
    GOAL_WINDOW_DAYS,
    GoalEvent,
    SOURCE_OPTIONS,
    SourceFilter,
    TIMEFRAMES,
    Timeframe,
} from '../prototypeData'
import { usePrototypeState } from './PrototypeState'

export function TimeframePicker(): JSX.Element {
    const { timeframe, setTimeframe } = usePrototypeState()
    return (
        <span data-attr="messaging-timeframe">
            <LemonSegmentedButton<Timeframe>
                size="small"
                value={timeframe}
                onChange={setTimeframe}
                options={TIMEFRAMES}
            />
        </span>
    )
}

export function ChannelPicker(): JSX.Element {
    const { channel, setChannel } = usePrototypeState()
    return (
        <span data-attr="messaging-channel-filter">
            <LemonSegmentedButton<ChannelFilter>
                size="small"
                value={channel}
                onChange={setChannel}
                options={CHANNEL_OPTIONS}
            />
        </span>
    )
}

export function SourcePicker(): JSX.Element {
    const { source, setSource } = usePrototypeState()
    return (
        <LemonSelect<SourceFilter>
            size="small"
            value={source}
            onChange={setSource}
            options={SOURCE_OPTIONS}
            dropdownMatchSelectWidth={false}
        />
    )
}

export function GoalPicker({ fullWidth = false }: { fullWidth?: boolean }): JSX.Element {
    const { goal, setGoal } = usePrototypeState()
    return (
        <span data-attr="messaging-goal-picker" className={fullWidth ? 'block w-full' : undefined}>
            <LemonSelect<GoalEvent>
                size="small"
                value={goal}
                onChange={setGoal}
                fullWidth={fullWidth}
                dropdownMatchSelectWidth={false}
                options={GOALS.map((g) => ({
                    value: g.value,
                    label: g.label,
                    labelInMenu: (
                        <div className="flex flex-col">
                            <code>{g.label}</code>
                            <span className="text-xs text-tertiary">
                                Counts if it happens within {GOAL_WINDOW_DAYS} days
                            </span>
                        </div>
                    ),
                }))}
                renderButtonContent={(leaf) => (
                    <span className="flex items-center gap-1">
                        <IconTarget /> Goal: <code>{leaf?.label as string}</code> · {GOAL_WINDOW_DAYS}d window
                    </span>
                )}
            />
        </span>
    )
}

export function ControlsBar({ children }: { children?: React.ReactNode }): JSX.Element {
    return (
        <div className="flex flex-wrap items-center gap-2">
            <TimeframePicker />
            <ChannelPicker />
            <SourcePicker />
            <GoalPicker />
            {children && <div className="ml-auto flex items-center gap-2">{children}</div>}
        </div>
    )
}
