import { useActions, useValues } from 'kea'
import { ChangeEvent, FormEvent } from 'react'

import {
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldDescription,
    FieldError,
    FieldGroup,
    FieldLabel,
    Textarea,
} from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { GoalInsightPicker } from './GoalInsightPicker'
import { isForbiddenLoadError, MAX_GOAL_TEXT_LENGTH } from './overviewHelpers'
import { spaceOverviewLogic } from './spaceOverviewLogic'

export interface GoalEditorDialogProps {
    spaceId: SpaceId
}

export function GoalEditorDialog({ spaceId }: GoalEditorDialogProps): JSX.Element {
    const logic = spaceOverviewLogic({ spaceId })
    const {
        goalEditorOpen,
        goalEditorMode,
        goalEditorText,
        goalEditorInsightShortId,
        goalEditorInsightName,
        goalEditorSaving,
        goalEditorError,
        goalEditorTextError,
        goalEditorInsightError,
        resolvedInsightOptions,
        insightOptionsLoading,
        insightOptionsError,
        insightOptionsUnavailable,
        insightSearch,
    } = useValues(logic)
    const { closeGoalEditor, setGoalText, setGoalInsight, setInsightSearch, saveGoal } = useActions(logic)

    const isEditing = goalEditorMode === 'edit'
    const savingReason = goalEditorSaving ? 'Saving goal' : undefined

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        saveGoal()
    }

    return (
        <Credenza
            open={goalEditorOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !goalEditorSaving) {
                    closeGoalEditor()
                }
            }}
            disablePointerDismissal={goalEditorSaving}
        >
            <CredenzaContent>
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>{isEditing ? 'Edit goal' : 'Add goal'}</CredenzaTitle>
                        <CredenzaDescription>
                            State what this space is trying to achieve, and optionally attach a saved insight to show
                            inline.
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <FieldGroup>
                            {goalEditorError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-space-goal-editor-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{goalEditorError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            <Field data-invalid={Boolean(goalEditorTextError)}>
                                <FieldLabel htmlFor="signals-space-goal-text">Goal</FieldLabel>
                                <Textarea
                                    id="signals-space-goal-text"
                                    autoFocus
                                    rows={3}
                                    placeholder="e.g. Keep checkout completion above 65% on web and mobile."
                                    value={goalEditorText}
                                    maxLength={MAX_GOAL_TEXT_LENGTH}
                                    aria-invalid={Boolean(goalEditorTextError)}
                                    disabledReason={savingReason}
                                    onChange={(event: ChangeEvent<HTMLTextAreaElement>) =>
                                        setGoalText(event.target.value)
                                    }
                                    data-attr="inbox-space-goal-text-input"
                                />
                                {goalEditorTextError ? (
                                    <FieldError data-attr="inbox-space-goal-text-error">
                                        {goalEditorTextError}
                                    </FieldError>
                                ) : (
                                    <FieldDescription>
                                        Scouts running in this space read every goal before choosing what to
                                        investigate.
                                    </FieldDescription>
                                )}
                            </Field>

                            <Field data-invalid={Boolean(goalEditorInsightError)}>
                                <FieldLabel htmlFor="signals-space-goal-insight">Saved insight (optional)</FieldLabel>
                                <GoalInsightPicker
                                    id="signals-space-goal-insight"
                                    selectedShortId={goalEditorInsightShortId}
                                    selectedName={goalEditorInsightName}
                                    options={resolvedInsightOptions}
                                    loading={insightOptionsLoading}
                                    unavailable={insightOptionsUnavailable}
                                    forbidden={isForbiddenLoadError(insightOptionsError)}
                                    search={insightSearch}
                                    disabledReason={savingReason}
                                    invalid={Boolean(goalEditorInsightError)}
                                    onSearchChange={setInsightSearch}
                                    onSelect={setGoalInsight}
                                />
                                {goalEditorInsightError ? (
                                    <FieldError data-attr="inbox-space-goal-insight-error">
                                        {goalEditorInsightError}
                                    </FieldError>
                                ) : (
                                    <FieldDescription>
                                        The insight renders inline beneath the goal for teammates who can view it.
                                    </FieldDescription>
                                )}
                            </Field>
                        </FieldGroup>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={
                                <Button
                                    type="button"
                                    variant="outline"
                                    disabledReason={savingReason}
                                    data-attr="inbox-space-goal-editor-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={goalEditorSaving}
                            data-attr="inbox-space-goal-editor-submit"
                        >
                            {isEditing ? 'Save goal' : 'Add goal'}
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
