// PROTOTYPE (throwaway): the goal event, picked right where the sentence names it.
import { IconChevronDown } from '@posthog/icons'
import { LemonDropdown, LemonSegmentedButton } from '@posthog/lemon-ui'

import { GOALS, GOAL_WINDOWS, GoalWindow } from '../prototypeData'
import { usePrototypeState } from '../shared/PrototypeState'

export function GoalInline(): JSX.Element {
    const { goal, setGoal, window, setWindow } = usePrototypeState()
    return (
        <LemonDropdown
            closeOnClickInside={false}
            placement="bottom-start"
            overlay={
                <div className="flex w-72 flex-col gap-2 p-2" data-attr="messaging-goal-panel">
                    <div className="text-xs font-semibold text-secondary">Goal event</div>
                    <ul className="m-0 flex list-none flex-col gap-0.5 p-0">
                        {GOALS.map((g) => (
                            <li key={g.value}>
                                <button
                                    type="button"
                                    onClick={() => setGoal(g.value)}
                                    className={`w-full cursor-pointer rounded px-2 py-1.5 text-left font-mono text-sm hover:bg-surface-secondary ${g.value === goal ? 'bg-surface-secondary font-semibold' : ''}`}
                                >
                                    {g.label}
                                </button>
                            </li>
                        ))}
                    </ul>
                    <div className="text-xs font-semibold text-secondary">Counts if it happens within</div>
                    <LemonSegmentedButton<GoalWindow>
                        size="xsmall"
                        fullWidth
                        value={window}
                        onChange={setWindow}
                        options={GOAL_WINDOWS.map((d) => ({ value: d, label: `${d} ${d === 1 ? 'day' : 'days'}` }))}
                    />
                    <p className="m-0 text-[11px] text-tertiary">of a click or tap on the message.</p>
                </div>
            }
        >
            <button
                type="button"
                className="inline-flex cursor-pointer items-center gap-0.5 rounded px-0.5 font-mono text-primary underline decoration-accent decoration-dotted decoration-2 underline-offset-4 hover:bg-surface-secondary"
                data-attr="messaging-goal-inline"
            >
                {goal}
                <IconChevronDown className="text-secondary" />
            </button>
        </LemonDropdown>
    )
}
