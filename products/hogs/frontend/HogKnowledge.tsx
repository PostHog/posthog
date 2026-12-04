import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconPlus } from '@posthog/icons'
import { Button, Textarea } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { Goal, HogContext, HogSectionProps, hogUrl } from './hogSections'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

function amount(value: number, unit: string): string {
    const n = value.toLocaleString(undefined, { maximumFractionDigits: 2 })
    return unit === '%' ? `${n}%` : unit ? `${n} ${unit}` : n
}

interface GoalReading {
    value: string
    reference: string
    fill: number
    marks: number[]
    over: boolean
}

function goalReading({ progress }: Goal): GoalReading | null {
    if (!progress) {
        return null
    }
    const current = 'Target' in progress ? progress.Target.current : progress.Guardrail.current
    const marks =
        'Target' in progress
            ? [progress.Target.target]
            : progress.Guardrail.low > 0
              ? [progress.Guardrail.low, progress.Guardrail.high]
              : [progress.Guardrail.high]
    const max = Math.max(current, ...marks) * 1.15 || 1
    const position = (value: number): number => Math.min(100, Math.max(0, (value / max) * 100))
    if ('Target' in progress) {
        const { target, unit } = progress.Target
        return {
            value: amount(current, unit),
            reference: `target ${amount(target, unit)}`,
            fill: position(current),
            marks: marks.map(position),
            over: false,
        }
    }
    const { low, high, unit } = progress.Guardrail
    const over = current > high || current < low
    return {
        value: amount(current, unit),
        reference:
            (over ? (current > high ? 'over ' : 'under ') : '') +
            (low > 0 ? `range ${amount(low, unit)}–${amount(high, unit)}` : `limit ${amount(high, unit)}`),
        fill: position(current),
        marks: marks.map(position),
        over,
    }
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
    const header = useHogHeaderActions()
    const { topic } = context
    const goals = topic.goals ?? []
    const askGoal = hogUrl(hog) + '?draft=' + encodeURIComponent('Add a goal for this Hog: ')

    useEffect(() => {
        if (item) {
            document.getElementById(`hogs-goal-${item}`)?.scrollIntoView({ block: 'nearest' })
        }
    }, [item])
    return (
        <div className="HogsSection HogsKnowledge" data-section="mission">
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {header &&
                createPortal(
                    <Button
                        size="sm"
                        variant="outline"
                        nativeButton={false}
                        data-attr="hogs-goal-new"
                        render={<LinkPrimitive to={askGoal} />}
                    >
                        <IconPlus /> New goal
                    </Button>,
                    header
                )}
            <section className="HogsMissionBlock">
                <h3 className="HogsKnowledgeLabel">
                    Mission
                    {!editing && (
                        <Button
                            ref={editButton}
                            size="sm"
                            variant="link-muted"
                            className="HogsInlineAction"
                            aria-label="Edit mission"
                            data-attr="hogs-mission-edit"
                            onClick={() => {
                                setMission(topic.mission)
                                setEditing(true)
                            }}
                        >
                            Edit
                        </Button>
                    )}
                </h3>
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
            </section>
            <section>
                <h3 className="HogsKnowledgeLabel">Goals{goals.length > 0 && ` · ${goals.length}`}</h3>
                {goals.length ? (
                    <div className="HogsGoals">
                        {goals.map((g) => {
                            const reading = goalReading(g)
                            return (
                                <div
                                    className="HogsGoal"
                                    id={`hogs-goal-${g.id}`}
                                    key={g.id}
                                    data-over={reading?.over ? '' : undefined}
                                >
                                    <div className="HogsGoal__line">
                                        <button
                                            type="button"
                                            className="HogsGoal__main"
                                            aria-pressed={g.id === item}
                                            data-attr="hogs-goal-select"
                                            onClick={() => onItem(g.id === item ? null : g.id)}
                                        >
                                            {g.text}
                                        </button>
                                        {reading && (
                                            <span className="HogsGoal__readout">
                                                <strong>{reading.value}</strong> {reading.reference}
                                            </span>
                                        )}
                                    </div>
                                    {reading ? (
                                        <svg className="HogsGoal__track" aria-hidden>
                                            <rect className="HogsGoal__rail" y="5" width="100%" height="4" rx="2" />
                                            <rect
                                                className="HogsGoal__fill"
                                                y="5"
                                                width={`${reading.fill}%`}
                                                height="4"
                                                rx="2"
                                            />
                                            {reading.marks.map((mark, index) => (
                                                <rect
                                                    key={index}
                                                    className="HogsGoal__mark"
                                                    x={`${mark}%`}
                                                    transform="translate(-1 0)"
                                                    width="2"
                                                    height="14"
                                                    rx="1"
                                                />
                                            ))}
                                        </svg>
                                    ) : (
                                        <p className="HogsGoal__empty">
                                            Not measured yet.{' '}
                                            <LinkPrimitive
                                                data-attr="hogs-goal-suggest-measure"
                                                to={
                                                    hogUrl(hog) +
                                                    '?draft=' +
                                                    encodeURIComponent(`Suggest how to measure the goal "${g.text}"`)
                                                }
                                            >
                                                Suggest a measure
                                            </LinkPrimitive>
                                        </p>
                                    )}
                                </div>
                            )
                        })}
                    </div>
                ) : (
                    <p className="HogsSectionIntro">No goals yet. Tell the agent in chat what success looks like.</p>
                )}
            </section>
        </div>
    )
}
