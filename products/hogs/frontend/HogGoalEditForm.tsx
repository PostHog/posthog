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

import type { HogGoalApi, HogGoalInsightApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogGoalDirectionChoice } from './HogGoalDirectionChoice'
import type { GoalDirection } from './hogGoalTrend'
import { HogInsightPicker } from './HogInsightPicker'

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
    const [insight, setInsight] = useState<HogGoalInsightApi | null>(goal.insight ?? null)
    const [direction, setDirection] = useState<GoalDirection>(goal.better_when)
    const linking = !goal.insight
    const insightChanged = !!insight && insight.short_id !== goal.insight?.short_id
    const directionChanged = direction !== goal.better_when
    const missing = !insight
        ? 'Choose a saved insight'
        : !insightChanged && !directionChanged
          ? 'Change the insight or what counts as better'
          : undefined

    const save = async (): Promise<void> => {
        if (!insight || missing || busy) {
            return
        }
        const insightSaved =
            !insightChanged ||
            !!(await run({ kind: 'SetGoalInsight', goal: goal.id, insight_short_id: insight.short_id }))
        const directionSaved =
            insightSaved &&
            (!directionChanged || !!(await run({ kind: 'SetGoalDirection', goal: goal.id, better_when: direction })))
        if (directionSaved) {
            onClose()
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
                    <CredenzaTitle>{linking ? 'Link an insight' : 'Edit goal'}</CredenzaTitle>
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
                            {!linking && (
                                <FieldDescription>A change clears the trend until the next check.</FieldDescription>
                            )}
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
                        {linking ? 'Link insight' : 'Save'}
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
