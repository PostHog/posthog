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

import { spacesListLogic } from '../spacesListLogic'
import { ReportSpacesDialogBody } from './ReportSpacesDialogBody'
import { reportSpacesDialogLogic } from './reportSpacesDialogLogic'

function resolveSaveDisabledReason(params: {
    spacesLoaded: boolean
    spacesLoading: boolean
    spacesUnavailable: boolean
    spacesCount: number
    hasChanges: boolean
}): string | undefined {
    if ((!params.spacesLoaded && !params.spacesUnavailable) || (params.spacesLoading && params.spacesCount === 0)) {
        return 'Loading spaces'
    }
    if (params.spacesUnavailable && params.spacesCount === 0) {
        return 'Load spaces to save changes'
    }
    if (params.spacesCount === 0) {
        return 'No spaces available'
    }
    return !params.hasChanges ? 'No changes to save' : undefined
}

export function ReportSpacesDialogContent(): JSX.Element {
    const { isOpen, reportTitle, selectedSpaceIds, saving, saveError, hasChanges } = useValues(reportSpacesDialogLogic)
    const { closeDialog, toggleSpace, saveReportSpaces } = useActions(reportSpacesDialogLogic)
    const { spaces, spacesLoaded, spacesLoading, spacesResponseLoading, spacesUnavailable } = useValues(spacesListLogic)
    const { loadSpaces } = useActions(spacesListLogic)

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        saveReportSpaces()
    }

    const saveDisabledReason = resolveSaveDisabledReason({
        spacesLoaded,
        spacesLoading,
        spacesUnavailable,
        spacesCount: spaces.length,
        hasChanges,
    })

    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open: boolean) => {
                if (!open) {
                    closeDialog()
                }
            }}
        >
            <CredenzaContent data-attr="inbox-report-spaces-dialog">
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>Add to space</CredenzaTitle>
                        <CredenzaDescription className="truncate">{reportTitle}</CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <div className="flex min-w-0 flex-col gap-3">
                            {saveError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-report-spaces-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{saveError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            <ReportSpacesDialogBody
                                spaces={spaces}
                                spacesLoaded={spacesLoaded}
                                spacesLoading={spacesLoading}
                                spacesResponseLoading={spacesResponseLoading}
                                spacesUnavailable={spacesUnavailable}
                                selectedSpaceIds={selectedSpaceIds}
                                saving={saving}
                                onToggleSpace={toggleSpace}
                                onRetry={() => loadSpaces()}
                                onClose={closeDialog}
                            />
                        </div>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={<Button type="button" variant="outline" data-attr="inbox-report-spaces-cancel" />}
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={saving}
                            disabledReason={saveDisabledReason}
                            data-attr="inbox-report-spaces-save"
                        >
                            Save
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
