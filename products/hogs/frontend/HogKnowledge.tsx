import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useRef, useState } from 'react'

import { IconChevronRight, IconTarget } from '@posthog/icons'
import { Button, Textarea } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { Goal, HogContext, HogSectionProps, hogUrl } from './hogSections'
import { useHogCommand } from './useHogCommand'

function progressLabel({ progress }: Goal): string {
    if (!progress) {
        return 'Not measured yet'
    }
    if ('Target' in progress) {
        const { current, target, unit } = progress.Target
        return `Target · ${current} of ${target} ${unit}`
    }
    const { current, low, high, unit } = progress.Guardrail
    return `Guardrail · ${current} ${unit}, keep within ${low}–${high}`
}

function goalOnTrack({ progress }: Goal): boolean {
    if (!progress) {
        return false
    }
    if ('Target' in progress) {
        return progress.Target.target !== 0 && progress.Target.current / progress.Target.target >= 0.5
    }
    const { current, low, high } = progress.Guardrail
    return current >= low && current <= high
}

function GoalProgress({ goal, hog }: { goal: Goal; hog: string }): JSX.Element {
    const value = goal.progress
    if (!value) {
        return (
            <article className="HogsCard">
                <h3>Not measured yet</h3>
                <p>Ask the agent how to measure this goal.</p>
                <Link
                    to={hogUrl(hog) + '?draft=' + encodeURIComponent(`Suggest how to measure the goal "${goal.text}"`)}
                >
                    Suggest a measure
                </Link>
            </article>
        )
    }
    const target = 'Target' in value
    const current = target ? value.Target.current : value.Guardrail.current
    const min = target ? 0 : Math.min(0, value.Guardrail.low, current)
    const max = target ? value.Target.target : Math.max(current, value.Guardrail.high)
    const ratio = max === min ? 0 : Math.min(1, Math.max(0, (current - min) / (max - min)))
    const onTrack = goalOnTrack(goal)
    return (
        <article className="HogsCard">
            <div className="HogsRecord">
                <strong>
                    {target
                        ? `${current} of ${value.Target.target} ${value.Target.unit}`
                        : `${current} ${value.Guardrail.unit}`}
                </strong>
                <span className="HogsGoalStatus" data-status={onTrack ? 'on' : 'off'}>
                    {onTrack ? 'On track' : 'Behind'}
                </span>
            </div>
            {target ? (
                <progress className="HogsGoalTrack" aria-label="Goal progress" value={ratio} max={1} />
            ) : (
                <svg width="100%" height="12" role="img" aria-label={progressLabel(goal)}>
                    <rect y="4" width="100%" height="4" rx="2" fill="var(--color-bg-fill-secondary)" />
                    <rect
                        y="4"
                        height="4"
                        rx="2"
                        fill="var(--color-bg-fill-success-secondary)"
                        x={`${(100 * (value.Guardrail.low - min)) / Math.max(Number.EPSILON, max - min)}%`}
                        width={`${(100 * (value.Guardrail.high - value.Guardrail.low)) / Math.max(Number.EPSILON, max - min)}%`}
                    />
                    <line
                        x1={`${ratio * 100}%`}
                        x2={`${ratio * 100}%`}
                        y1="1"
                        y2="11"
                        stroke="var(--color-text-primary)"
                        strokeWidth="3"
                    />
                </svg>
            )}
        </article>
    )
}

export function HogKnowledge({
    context,
    project,
    hog,
    item,
    onItem,
}: HogSectionProps & { context: HogContext }): JSX.Element {
    const [editing, setEditingState] = useState(false)
    const editButton = useRef<HTMLButtonElement>(null)
    const setEditing = (value: boolean): void => {
        setEditingState(value)
        if (!value) {
            requestAnimationFrame(() => editButton.current?.focus())
        }
    }
    const [mission, setMission] = useState('')
    const { run, busy, error } = useHogCommand(project, hog)
    const { topic } = context
    const goals = topic.goals ?? []
    const askGoal = hogUrl(hog) + '?draft=' + encodeURIComponent('Add a goal for this Hog: ')
    const goal = goals.find((g) => g.id === item)
    return (
        <div className="HogsSection HogsKnowledge" data-section="mission">
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {goal ? (
                <>
                    <h2>{goal.text}</h2>
                    <h3>Progress</h3>
                    <GoalProgress goal={goal} hog={hog} />
                </>
            ) : (
                <>
                    <div className="HogsSection__title">
                        <h2>Mission</h2>
                        {!editing && (
                            <Button
                                ref={editButton}
                                size="sm"
                                variant="outline"
                                aria-label="Edit mission"
                                onClick={() => {
                                    setMission(topic.mission)
                                    setEditing(true)
                                }}
                            >
                                Edit
                            </Button>
                        )}
                    </div>
                    <article className="HogsCard">
                        {editing ? (
                            <form
                                onSubmit={async (event) => {
                                    event.preventDefault()
                                    if (await run({ kind: 'SetMission', mission: mission.trim() })) {
                                        setEditing(false)
                                    }
                                }}
                            >
                                <Textarea
                                    autoFocus
                                    aria-label="Mission"
                                    value={mission}
                                    onChange={(e) => setMission(e.target.value)}
                                    onKeyDown={(e) => {
                                        if (e.key === 'Escape') {
                                            e.preventDefault()
                                            setEditing(false)
                                        }
                                    }}
                                />
                                <div className="HogsActions">
                                    <Button type="button" onClick={() => setEditing(false)}>
                                        Cancel
                                    </Button>
                                    <Button
                                        type="submit"
                                        variant="primary"
                                        disabled={busy || !mission.trim() || mission.trim() === topic.mission}
                                    >
                                        Save
                                    </Button>
                                </div>
                            </form>
                        ) : (
                            <p className="HogsMission whitespace-pre-wrap">{topic.mission || 'No mission yet'}</p>
                        )}
                    </article>
                    <div className="HogsSection__title">
                        <h2>Goals</h2>
                        <Button
                            size="sm"
                            variant="outline"
                            nativeButton={false}
                            render={<LinkPrimitive to={askGoal} />}
                        >
                            New goal
                        </Button>
                    </div>
                    <div className="HogsCard">
                        {goals.length ? (
                            goals.map((g) => (
                                <button className="HogsDetailRow HogsGoalRow" key={g.id} onClick={() => onItem(g.id)}>
                                    <span className="HogsRowGlyph">
                                        <IconTarget />
                                    </span>
                                    <span className="flex-1">
                                        <strong>{g.text}</strong>
                                        <small>{progressLabel(g)}</small>
                                    </span>
                                    {g.progress && (
                                        <span className="HogsGoalStatus" data-status={goalOnTrack(g) ? 'on' : 'off'}>
                                            {goalOnTrack(g) ? 'On track' : 'Off track'}
                                        </span>
                                    )}
                                    <IconChevronRight className="size-4" />
                                </button>
                            ))
                        ) : (
                            <>
                                <h3>No goals yet</h3>
                                <p>Tell the agent in chat what success looks like.</p>
                            </>
                        )}
                    </div>
                </>
            )}
        </div>
    )
}
