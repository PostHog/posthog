import { useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    Input,
    RadioGroup,
    RadioGroupItem,
} from '@posthog/quill'

import type { HogGoalInsightApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogGoalDirectionChoice } from './HogGoalDirectionChoice'
import { HogGoalRhythmChoice } from './HogGoalRhythmChoice'
import {
    DIRECTION_LABELS,
    type GoalDirection,
    type GoalPeriod,
    type GoalRole,
    PERIOD_LABELS,
    hasDigits,
} from './hogGoalTrend'
import { HogInsightPicker } from './HogInsightPicker'
import { hogUrl } from './hogSections'

type Measure = 'pick' | 'create'

const ROLE_TITLES: Record<GoalRole, string> = {
    primary: 'New primary goal',
    secondary: 'New secondary goal',
}

const ROLE_DESCRIPTIONS: Record<GoalRole, string> = {
    primary: 'The number this Hog works to move.',
    secondary: 'A number that must not get worse while the primary goal moves.',
}

const DIGITS_ERROR = 'Write the goal without numbers.'

function goalChatRequest(goal: string, role: GoalRole, direction: GoalDirection, period: GoalPeriod | null): string {
    const rhythm = period ? ` Check it ${PERIOD_LABELS[period].toLowerCase()}.` : ''
    return `Add the ${role} goal “${goal}”. ${DIRECTION_LABELS[direction]}.${rhythm} Create a saved insight that measures it, then add the goal with that insight.`
}

function rhythmHelp(period: GoalPeriod | null): string {
    return period
        ? `The Hog compares each complete ${period} with the normal range.`
        : 'The Hog picks the period from the insight and its data.'
}

export function HogGoalForm({
    project,
    hog,
    role,
    onClose,
}: {
    project: number
    hog: string
    role: GoalRole
    onClose: () => void
}): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'goal-form' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [text, setText] = useState('')
    const [measure, setMeasure] = useState<Measure>('pick')
    const [insight, setInsight] = useState<HogGoalInsightApi | null>(null)
    const [direction, setDirection] = useState<GoalDirection>('up')
    const [period, setPeriod] = useState<GoalPeriod | null>(null)
    const [added, setAdded] = useState<string | null>(null)
    const goal = text.trim()
    const picking = measure === 'pick'
    const numbered = hasDigits(goal)
    const missing = !goal
        ? 'Write the goal first'
        : numbered
          ? DIGITS_ERROR
          : picking && !insight
            ? 'Choose a saved insight'
            : undefined

    const addGoal = async (picked: HogGoalInsightApi): Promise<string | null> => {
        if (added) {
            return added
        }
        const envelope = await run({
            kind: 'AddGoal',
            text: goal,
            insight_short_id: picked.short_id,
            role,
            better_when: direction,
        })
        const id = envelope?.id ?? null
        setAdded(id)
        return id
    }

    const submit = async (): Promise<void> => {
        if (missing || busy) {
            return
        }
        if (picking && insight) {
            const id = await addGoal(insight)
            const saved = !!id && (!period || !!(await run({ kind: 'SetGoalRhythm', goal: id, period })))
            if (saved) {
                onClose()
            }
            return
        }
        const sent = await run({
            kind: 'Chat',
            message_id: crypto.randomUUID(),
            task_id: crypto.randomUUID(),
            text: goalChatRequest(goal, role, direction, period),
        })
        if (sent) {
            onClose()
            router.actions.push(hogUrl(hog))
        }
    }

    return (
        <Credenza
            open
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-115">
                <CredenzaHeader>
                    <CredenzaTitle>{ROLE_TITLES[role]}</CredenzaTitle>
                    <CredenzaDescription>{ROLE_DESCRIPTIONS[role]}</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody>
                    <form
                        id="hogs-goal-form"
                        className="flex flex-col gap-4"
                        onSubmit={(event) => {
                            event.preventDefault()
                            void submit()
                        }}
                    >
                        <Field data-invalid={numbered ? true : undefined}>
                            <FieldLabel htmlFor="hogs-goal-text">Goal</FieldLabel>
                            <Input
                                id="hogs-goal-text"
                                autoFocus
                                required
                                maxLength={500}
                                placeholder={role === 'primary' ? 'Improve signup activation' : 'Keep uploads reliable'}
                                aria-invalid={numbered || undefined}
                                disabled={!!added}
                                value={text}
                                onChange={(event) => setText(event.target.value)}
                            />
                            {numbered ? (
                                <FieldError>{DIGITS_ERROR}</FieldError>
                            ) : (
                                <FieldDescription>Write it without numbers. The insight measures it.</FieldDescription>
                            )}
                        </Field>
                        <Field data-invalid={error ? true : undefined}>
                            <FieldLabel>How to measure it</FieldLabel>
                            <RadioGroup
                                value={measure}
                                disabled={!!added}
                                onValueChange={(next) => setMeasure(next === 'create' ? 'create' : 'pick')}
                            >
                                <RadioGroupItem value="pick" data-attr="hogs-goal-measure-pick">
                                    Pick a saved insight
                                </RadioGroupItem>
                                {picking && (
                                    <div className="HogsGoalForm__picker">
                                        <HogInsightPicker
                                            project={project}
                                            id="hogs-goal-insight"
                                            value={insight}
                                            invalid={!!error}
                                            onChange={setInsight}
                                        />
                                    </div>
                                )}
                                <RadioGroupItem value="create" data-attr="hogs-goal-measure-create">
                                    Let the Hog create one
                                </RadioGroupItem>
                            </RadioGroup>
                            <FieldDescription>
                                {picking
                                    ? 'The goal links to the insight. The insight stays in PostHog if you remove the goal.'
                                    : 'The Hog makes a saved insight in chat, then adds the goal with it.'}
                            </FieldDescription>
                            {error && <FieldError>{error}</FieldError>}
                        </Field>
                        <Field>
                            <FieldLabel id="hogs-goal-direction-label">What counts as better</FieldLabel>
                            <HogGoalDirectionChoice
                                labelledBy="hogs-goal-direction-label"
                                value={direction}
                                disabled={!!added}
                                onChange={setDirection}
                            />
                        </Field>
                        <Field>
                            <FieldLabel id="hogs-goal-rhythm-label">How often to check</FieldLabel>
                            <HogGoalRhythmChoice
                                labelledBy="hogs-goal-rhythm-label"
                                automatic
                                value={period}
                                onChange={setPeriod}
                            />
                            <FieldDescription>{rhythmHelp(period)}</FieldDescription>
                        </Field>
                    </form>
                </CredenzaBody>
                <CredenzaFooter>
                    <Button type="button" variant="outline" onClick={onClose}>
                        Cancel
                    </Button>
                    <Button
                        type="submit"
                        form="hogs-goal-form"
                        variant="primary"
                        loading={busy}
                        disabledReason={missing}
                        data-attr={picking ? 'hogs-goal-add' : 'hogs-goal-ask'}
                    >
                        {picking ? 'Add goal' : 'Ask the Hog'}
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
