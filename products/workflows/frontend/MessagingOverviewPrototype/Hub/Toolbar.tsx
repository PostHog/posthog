// PROTOTYPE (throwaway): the hub's one toolbar. Timeframe and the message filter on the left, New on the right.
import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { TIMEFRAMES, Timeframe } from '../prototypeData'
import { NewMenu } from '../shared/NewMenu'
import { usePrototypeState } from '../shared/PrototypeState'
import { MessageFilter } from './MessageFilter'

export function Toolbar(): JSX.Element {
    const { timeframe, setTimeframe } = usePrototypeState()
    return (
        <div className="flex flex-wrap items-center gap-2">
            <span data-attr="messaging-timeframe">
                <LemonSegmentedButton<Timeframe>
                    size="small"
                    value={timeframe}
                    onChange={setTimeframe}
                    options={TIMEFRAMES}
                />
            </span>
            <MessageFilter />
            <div className="ml-auto">
                <NewMenu />
            </div>
        </div>
    )
}
