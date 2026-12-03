import './hogWork.scss'

import { IconCheck, IconX } from '@posthog/icons'

export type HogTaskState = 'Todo' | 'InProgress' | 'NeedsYou' | 'Done' | 'Failed'

const labels: Record<HogTaskState, string> = {
    Todo: 'To do',
    InProgress: 'In progress',
    NeedsYou: 'Needs you',
    Done: 'Done',
    Failed: 'Failed',
}

export function HogTaskMark({ state }: { state: HogTaskState }): JSX.Element {
    return (
        <span className="HogsTaskMark" data-state={state} role="img" aria-label={labels[state]} title={labels[state]}>
            {state === 'Done' && <IconCheck />}
            {state === 'Failed' && <IconX />}
        </span>
    )
}
