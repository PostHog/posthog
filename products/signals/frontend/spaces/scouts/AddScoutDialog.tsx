import { useActions, useValues } from 'kea'
import { FormEvent } from 'react'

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
} from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { AddScoutDialogBody } from './AddScoutDialogBody'
import { MAX_SCOUTS_PER_ADD_REQUEST, spaceScoutsLogic } from './spaceScoutsLogic'

export interface AddScoutDialogProps {
    spaceId: SpaceId
}

function addScoutSubmitDisabledReason(params: {
    addDialogLoading: boolean
    addDialogUnavailable: boolean
    selectionCount: number
}): string | undefined {
    if (params.addDialogLoading) {
        return 'Loading scouts'
    }
    if (params.addDialogUnavailable) {
        return 'Could not load scouts'
    }
    return params.selectionCount === 0 ? 'Select at least one scout' : undefined
}

export function AddScoutDialog({ spaceId }: AddScoutDialogProps): JSX.Element {
    const logic = spaceScoutsLogic({ spaceId })
    const {
        addDialogOpen,
        addDialogLoading,
        addDialogSpacesUnavailable,
        addDialogUnavailable,
        addSearch,
        selectedScoutIds,
        addingScouts,
        addError,
        visibleProjectScouts,
        allProjectScoutsUnavailable,
        addableScouts,
        hasAddableScouts,
    } = useValues(logic)
    const { closeAddDialog, retryAddDialog, setAddSearch, toggleScoutSelection, submitAddScouts } = useActions(logic)

    const selectionCount = selectedScoutIds.length
    const atSelectionLimit = selectionCount >= MAX_SCOUTS_PER_ADD_REQUEST

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        submitAddScouts()
    }

    const rowDisabledReason = (scoutId: string): string | undefined => {
        if (addingScouts) {
            return 'Adding scouts'
        }
        if (atSelectionLimit && !selectedScoutIds.includes(scoutId)) {
            return `Add up to ${MAX_SCOUTS_PER_ADD_REQUEST} scouts at once`
        }
        return undefined
    }

    const submitDisabledReason = addScoutSubmitDisabledReason({
        addDialogLoading,
        addDialogUnavailable,
        selectionCount,
    })

    return (
        <Credenza
            open={addDialogOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !addingScouts) {
                    closeAddDialog()
                }
            }}
            disablePointerDismissal={addingScouts}
        >
            <CredenzaContent>
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>Add scouts</CredenzaTitle>
                        <CredenzaDescription>
                            Choose scouts to run in this space. A scout runs in at most one space, so adding one from
                            another space moves it here.
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <div className="flex flex-col gap-3">
                            {addError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-space-add-scouts-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{addError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            <AddScoutDialogBody
                                loading={addDialogLoading}
                                unavailable={addDialogUnavailable}
                                allProjectScoutsUnavailable={allProjectScoutsUnavailable}
                                spacesUnavailable={addDialogSpacesUnavailable}
                                hasAddableScouts={hasAddableScouts}
                                hasVisibleProjectScouts={Boolean(
                                    visibleProjectScouts && visibleProjectScouts.length > 0
                                )}
                                addableScouts={addableScouts}
                                search={addSearch}
                                selectedScoutIds={selectedScoutIds}
                                addingScouts={addingScouts}
                                rowDisabledReason={rowDisabledReason}
                                onRetry={() => retryAddDialog()}
                                onSearchChange={setAddSearch}
                                onToggleScout={toggleScoutSelection}
                            />
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={
                                <Button
                                    type="button"
                                    variant="outline"
                                    disabledReason={addingScouts ? 'Adding scouts' : undefined}
                                    data-attr="inbox-space-add-scouts-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={addingScouts}
                            disabledReason={submitDisabledReason}
                            data-attr="inbox-space-add-scouts-submit"
                        >
                            {selectionCount > 1 ? `Add ${selectionCount} scouts` : 'Add scout'}
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
