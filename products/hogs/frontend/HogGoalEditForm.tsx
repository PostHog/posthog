import { useAsyncActions, useValues } from 'kea'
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
} from '@posthog/quill'

import type { HogCommandApi, HogGoalApi, HogGoalInsightApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogGoalDirectionChoice } from './HogGoalDirectionChoice'
import { HogGoalRhythmChoice } from './HogGoalRhythmChoice'
import type { GoalDirection, GoalPeriod } from './hogGoalTrend'
import { HogInsightPicker } from './HogInsightPicker'

const RHYTHM_SOURCES = {
    derived: 'The Hog picked this from the insight and its data.',
    person: 'You picked this.',
} as const

export function HogGoalEditForm({
    project,
    hog,
    goal,
    onClose,
}: {
    project: number
    hog: string
    goal: HogGoalApi
    onClose: () => void
}): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'goal-edit' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [insight, setInsight] = useState<HogGoalInsightApi | null>(goal.insight)
    const [direction, setDirection] = useState<GoalDirection>(goal.better_when)
    const [period, setPeriod] = useState<GoalPeriod>(goal.rhythm.period)
    const insightChanged = !!insight && insight.short_id !== goal.insight.short_id
    const directionChanged = direction !== goal.better_when
    const periodChanged = period !== goal.rhythm.period
    const changes: HogCommandApi[] = [
        ...(insight && insightChanged
            ? [{ kind: 'SetGoalInsight' as const, goal: goal.id, insight_short_id: insight.short_id }]
            : []),
        ...(directionChanged ? [{ kind: 'SetGoalDirection' as const, goal: goal.id, better_when: direction }] : []),
        ...(periodChanged ? [{ kind: 'SetGoalRhythm' as const, goal: goal.id, period }] : []),
    ]
    const relearns = insightChanged || periodChanged
    const missing = !insight ? 'Choose a saved insight' : changes.length === 0 ? 'Change something to save' : undefined

    const save = async (): Promise<void> => {
        if (missing || busy) {
            return
        }
        for (const command of changes) {
            if (!(await run(command))) {
                return
            }
        }
        onClose()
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
                    <CredenzaTitle>Edit goal</CredenzaTitle>
                    <CredenzaDescription>{goal.text}</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody>
                    <form
                        id="hogs-goal-edit-form"
                        className="flex flex-col gap-4"
                        onSubmit={(event) => {
                            event.preventDefault()
                            void save()
                        }}
                    >
                        <Field data-invalid={error ? true : undefined}>
                            <FieldLabel htmlFor="hogs-goal-edit-insight">Saved insight</FieldLabel>
                            <HogInsightPicker
                                project={project}
                                id="hogs-goal-edit-insight"
                                value={insight}
                                invalid={!!error}
                                onChange={setInsight}
                            />
                            {error && <FieldError>{error}</FieldError>}
                        </Field>
                        <Field>
                            <FieldLabel id="hogs-goal-edit-direction-label">What counts as better</FieldLabel>
                            <HogGoalDirectionChoice
                                labelledBy="hogs-goal-edit-direction-label"
                                value={direction}
                                disabled={busy}
                                onChange={setDirection}
                            />
                        </Field>
                        <Field>
                            <FieldLabel id="hogs-goal-edit-rhythm-label">How often to check</FieldLabel>
                            <HogGoalRhythmChoice
                                labelledBy="hogs-goal-edit-rhythm-label"
                                value={period}
                                disabled={busy}
                                onChange={(next) => next && setPeriod(next)}
                            />
                            <FieldDescription>
                                {relearns
                                    ? 'After you save, the Hog learns the normal range again.'
                                    : RHYTHM_SOURCES[goal.rhythm.source]}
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
                        form="hogs-goal-edit-form"
                        variant="primary"
                        loading={busy}
                        disabledReason={missing}
                        data-attr="hogs-goal-edit-save"
                    >
                        Save
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
