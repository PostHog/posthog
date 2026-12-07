import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconPlus } from '@posthog/icons'
import { Button, Field, FieldError, Textarea } from '@posthog/quill'

import type { HogGoalApi, HogTopicStateApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogGoalAcceptDialog } from './HogGoalAcceptDialog'
import { HogGoalEditForm } from './HogGoalEditForm'
import { HogGoalForm } from './HogGoalForm'
import { HogGoalRemoveDialog } from './HogGoalRemoveDialog'
import { HogGoalRow } from './HogGoalRow'
import { type GoalRole, goalResearch, goalRoles } from './hogGoalTrend'
import { HogNotFound } from './HogNotFound'
import { HogSectionProps } from './hogSections'
import { useHogHeaderActions } from './useHogHeaderActions'

export function HogKnowledge({
    context,
    project,
    hog,
    item,
    onItem,
}: HogSectionProps & { context: HogTopicStateApi }): JSX.Element {
    const [editing, setEditingState] = useState(false)
    const editButton = useRef<HTMLButtonElement>(null)
    const setEditing = (value: boolean): void => {
        setEditingState(value)
        if (!value) {
            requestAnimationFrame(() => editButton.current?.focus())
        }
    }
    const [mission, setMission] = useState('')
    const [openedWith, setOpenedWith] = useState('')
    const commandLogic = hogCommandLogic({ project, hog, intent: 'mission' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const goalsLogic = hogCommandLogic({ project, hog, intent: 'goals' })
    const { busy: goalsBusy, error: goalsError } = useValues(goalsLogic)
    const { runCommand: runGoal } = useAsyncActions(goalsLogic)
    const [creatingGoal, setCreatingGoal] = useState<GoalRole | null>(null)
    const [editingGoal, setEditingGoal] = useState<string | null>(null)
    const [acceptingGoal, setAcceptingGoal] = useState<string | null>(null)
    const [removingGoal, setRemovingGoal] = useState<string | null>(null)
    const header = useHogHeaderActions()
    const { topic } = context
    const goals = topic.goals
    const { primary, secondary } = goalRoles(goals)
    const nextRole: GoalRole = primary ? 'secondary' : 'primary'
    const liveGoal = (id: string | null): HogGoalApi | null => goals.find((g) => g.id === id) ?? null
    const editTarget = liveGoal(editingGoal)
    const acceptTarget = liveGoal(acceptingGoal)
    const removeTarget = liveGoal(removingGoal)
    const removeGoal = (goal: HogGoalApi): void => {
        if (goal.role === 'primary' && secondary.length > 0) {
            setRemovingGoal(goal.id)
        } else {
            void runGoal({ kind: 'RemoveGoal', goal: goal.id })
        }
    }
    const goalRow = (goal: HogGoalApi): JSX.Element => (
        <HogGoalRow
            key={goal.id}
            goal={goal}
            research={goalResearch(context, goal)}
            selected={goal.id === item}
            busy={goalsBusy}
            onSelect={() => onItem(goal.id === item ? null : goal.id)}
            onEdit={() => setEditingGoal(goal.id)}
            onAccept={() => setAcceptingGoal(goal.id)}
            onRemove={() => removeGoal(goal)}
            onCommand={(command) => void runGoal(command)}
        />
    )

    useEffect(() => {
        if (item) {
            document.getElementById(`hogs-goal-${item}`)?.scrollIntoView({ block: 'nearest' })
        }
    }, [item])
    const missingItem = !!item && !goals.some((g) => g.id === item)
    if (missingItem) {
        return (
            <HogNotFound
                title="Goal not found"
                description="It may have been removed, or the link is out of date."
                action="Back to mission and goals"
                onAction={() => onItem(null)}
            />
        )
    }
    return (
        <div className="HogsSection HogsKnowledge" data-section="mission">
            {error && !editing && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            {header &&
                createPortal(
                    <Button variant="outline" data-attr="hogs-goal-new" onClick={() => setCreatingGoal(nextRole)}>
                        <IconPlus /> New goal
                    </Button>,
                    header
                )}
            {creatingGoal && (
                <HogGoalForm project={project} hog={hog} role={creatingGoal} onClose={() => setCreatingGoal(null)} />
            )}
            {editTarget && (
                <HogGoalEditForm project={project} hog={hog} goal={editTarget} onClose={() => setEditingGoal(null)} />
            )}
            {acceptTarget && (
                <HogGoalAcceptDialog
                    project={project}
                    hog={hog}
                    goal={acceptTarget}
                    onClose={() => setAcceptingGoal(null)}
                />
            )}
            {removeTarget && (
                <HogGoalRemoveDialog
                    project={project}
                    hog={hog}
                    goal={removeTarget}
                    candidates={secondary}
                    onClose={() => setRemovingGoal(null)}
                />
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
                                setOpenedWith(topic.mission)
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
                            if (await run({ kind: 'SetMission', mission: mission.trim(), expected: openedWith })) {
                                setEditing(false)
                            }
                        }}
                    >
                        <Field data-invalid={error ? true : undefined}>
                            <Textarea
                                autoFocus
                                aria-label="Mission"
                                aria-invalid={error ? true : undefined}
                                value={mission}
                                onChange={(e) => setMission(e.target.value)}
                                onKeyDown={(e) => {
                                    if (e.key === 'Escape') {
                                        e.preventDefault()
                                        setEditing(false)
                                    }
                                }}
                            />
                            {error && <FieldError>{error}</FieldError>}
                        </Field>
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
            <section className="HogsGoalsBlock">
                {goalsError && (
                    <p role="alert" className="HogsGoalsBlock__error">
                        {goalsError}
                    </p>
                )}
                <div className="HogsGoalGroup" data-role="primary">
                    <h3 className="HogsKnowledgeLabel">Primary goal</h3>
                    <p className="HogsGoalGroup__intro">The number this Hog works to move.</p>
                    {primary ? (
                        <div className="HogsGoals">{goalRow(primary)}</div>
                    ) : (
                        <p className="HogsGoalGroup__empty">
                            No primary goal yet. Each goal links to a saved insight that measures it.{' '}
                            <Button
                                size="inline"
                                variant="link"
                                data-attr="hogs-goal-empty-add"
                                onClick={() => setCreatingGoal('primary')}
                            >
                                Add a primary goal
                            </Button>
                        </p>
                    )}
                </div>
                {(primary || secondary.length > 0) && (
                    <div className="HogsGoalGroup" data-role="secondary">
                        <h3 className="HogsKnowledgeLabel">
                            <span>Secondary goals {secondary.length > 0 && <small>{secondary.length}</small>}</span>
                        </h3>
                        <p className="HogsGoalGroup__intro">
                            Numbers that must not get worse while the primary goal moves.
                            {secondary.length === 0 && (
                                <>
                                    {' '}
                                    <Button
                                        size="inline"
                                        variant="link"
                                        data-attr="hogs-goal-empty-add-secondary"
                                        onClick={() => setCreatingGoal('secondary')}
                                    >
                                        Add a secondary goal
                                    </Button>
                                </>
                            )}
                        </p>
                        {secondary.length > 0 && <div className="HogsGoals">{secondary.map(goalRow)}</div>}
                    </div>
                )}
            </section>
        </div>
    )
}
