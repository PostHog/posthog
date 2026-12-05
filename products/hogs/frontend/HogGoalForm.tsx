import { useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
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
import { DIRECTION_LABELS, type GoalDirection } from './hogGoalTrend'
import { HogInsightPicker } from './HogInsightPicker'
import { hogUrl } from './hogSections'

type Measure = 'pick' | 'create'

function goalChatRequest(goal: string, direction: GoalDirection): string {
    return `Add the goal “${goal}”. ${DIRECTION_LABELS[direction]}. Create a saved insight that measures it, then add the goal with that insight.`
}

export function HogGoalForm({
    project,
    hog,
    onClose,
}: {
    project: number
    hog: string
    onClose: () => void
}): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'goal-form' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [text, setText] = useState('')
    const [measure, setMeasure] = useState<Measure>('pick')
    const [insight, setInsight] = useState<HogGoalInsightApi | null>(null)
    const [direction, setDirection] = useState<GoalDirection>('up')
    const goal = text.trim()
    const picking = measure === 'pick'
    const missing = !goal ? 'Write the goal first' : picking && !insight ? 'Choose a saved insight' : undefined

    const submit = async (): Promise<void> => {
        if (missing || busy) {
            return
        }
        if (picking && insight) {
            if (
                await run({ kind: 'AddGoal', text: goal, insight_short_id: insight.short_id, better_when: direction })
            ) {
                onClose()
            }
            return
        }
        const sent = await run({
            kind: 'Chat',
            message_id: crypto.randomUUID(),
            task_id: crypto.randomUUID(),
            text: goalChatRequest(goal, direction),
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
                    <CredenzaTitle>New goal</CredenzaTitle>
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
                        <Field>
                            <FieldLabel htmlFor="hogs-goal-text">Goal</FieldLabel>
                            <Input
                                id="hogs-goal-text"
                                autoFocus
                                required
                                maxLength={500}
                                placeholder="Improve signup activation"
                                value={text}
                                onChange={(event) => setText(event.target.value)}
                            />
                        </Field>
                        <Field data-invalid={error ? true : undefined}>
                            <FieldLabel>How to measure it</FieldLabel>
                            <RadioGroup
                                value={measure}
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
                                onChange={setDirection}
                            />
                            <FieldDescription>
                                Each day the Hog compares the last 7 days with the 7 days before.
                            </FieldDescription>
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
