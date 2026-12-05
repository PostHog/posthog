import './hogsWorkspace.scss'
import './hogKnowledge.scss'
import './hogWork.scss'

import { useAsyncActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconGraph, IconPlus, IconTrash } from '@posthog/icons'
import { Button, Field, FieldError, Textarea } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { InsightShortId } from '~/types'

import type { HogGoalApi, HogTopicStateApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogGoalCheck } from './HogGoalCheck'
import { hogGoalCheckLogic } from './hogGoalCheckLogic'
import { HogGoalEditForm } from './HogGoalEditForm'
import { HogGoalForm } from './HogGoalForm'
import { goalInvestigation } from './hogGoalTrend'
import { HogGoalTrendChip } from './HogGoalTrendChip'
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
    const { busy: removing, error: goalsError } = useValues(goalsLogic)
    const { runCommand: runGoal } = useAsyncActions(goalsLogic)
    const [creatingGoal, setCreatingGoal] = useState(false)
    const [editingGoal, setEditingGoal] = useState<HogGoalApi | null>(null)
    const { checkNotice, checkError } = useValues(hogGoalCheckLogic({ project, hog }))
    const header = useHogHeaderActions()
    const { topic } = context
    const goals = topic.goals
    const unlinked = goals.filter((g) => !g.insight).length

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
            {goalsError && (
                <p role="alert" className="text-danger">
                    {goalsError}
                </p>
            )}
            {header &&
                createPortal(
                    <Button variant="outline" data-attr="hogs-goal-new" onClick={() => setCreatingGoal(true)}>
                        <IconPlus /> New goal
                    </Button>,
                    header
                )}
            {creatingGoal && <HogGoalForm project={project} hog={hog} onClose={() => setCreatingGoal(false)} />}
            {editingGoal && (
                <HogGoalEditForm project={project} hog={hog} goal={editingGoal} onClose={() => setEditingGoal(null)} />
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
                <h3 className="HogsKnowledgeLabel">
                    <span>
                        Goals {goals.length > 0 && <small>{goals.length}</small>}
                        {unlinked > 0 && <small> · {unlinked} without an insight</small>}
                    </span>
                    {goals.length > 0 && <HogGoalCheck project={project} hog={hog} goals={goals} />}
                </h3>
                {checkNotice && (
                    <p role="status" className="HogsGoalCheckNotice">
                        {checkNotice}
                    </p>
                )}
                {checkError && (
                    <p role="alert" className="HogsGoalCheckNotice text-danger">
                        {checkError}
                    </p>
                )}
                {goals.length ? (
                    <div className="HogsGoals">
                        {goals.map((g) => (
                            <div className="HogsGoal" id={`hogs-goal-${g.id}`} key={g.id}>
                                <div className="HogsGoal__body">
                                    <button
                                        type="button"
                                        className="HogsGoal__main"
                                        aria-pressed={g.id === item}
                                        data-attr="hogs-goal-select"
                                        onClick={() => onItem(g.id === item ? null : g.id)}
                                    >
                                        <span>{g.text}</span>
                                    </button>
                                    <span className="HogsGoal__measure">
                                        {g.insight ? (
                                            <LinkPrimitive
                                                className="HogsGoal__insight"
                                                data-attr="hogs-goal-insight"
                                                to={urls.insightView(g.insight.short_id as InsightShortId)}
                                            >
                                                <IconGraph />
                                                <span>{g.insight.name}</span>
                                            </LinkPrimitive>
                                        ) : (
                                            <span className="HogsGoal__unlinked">No insight</span>
                                        )}
                                        <Button
                                            size="inline"
                                            variant={g.insight ? 'link-muted' : 'link'}
                                            data-attr={g.insight ? 'hogs-goal-edit' : 'hogs-goal-link-insight'}
                                            onClick={() => setEditingGoal(g)}
                                        >
                                            {g.insight ? 'Edit goal' : 'Link an insight'}
                                        </Button>
                                    </span>
                                </div>
                                <HogGoalTrendChip
                                    goal={g}
                                    hog={hog}
                                    investigation={
                                        g.trend?.direction === 'worse' ? goalInvestigation(context, g.id) : null
                                    }
                                />
                                <Button
                                    size="icon-sm"
                                    variant="link-muted"
                                    className="HogsGoal__remove"
                                    aria-label="Remove goal"
                                    tooltip="Remove goal"
                                    data-attr="hogs-goal-remove"
                                    disabled={removing}
                                    onClick={() => void runGoal({ kind: 'RemoveGoal', goal: g.id })}
                                >
                                    <IconTrash />
                                </Button>
                            </div>
                        ))}
                    </div>
                ) : (
                    <p className="HogsSectionIntro">
                        No goals yet. Each goal links to a saved insight that measures it.{' '}
                        <Button
                            size="inline"
                            variant="link"
                            data-attr="hogs-goal-empty-add"
                            onClick={() => setCreatingGoal(true)}
                        >
                            Add a goal
                        </Button>
                    </p>
                )}
            </section>
        </div>
    )
}
