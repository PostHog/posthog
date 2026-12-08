import { useActions, useValues } from 'kea'
import { useState } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldError,
    FieldLabel,
    Input,
} from '@posthog/quill'

import { splitPath } from '~/layout/panel-layout/ProjectTree/utils'

import { todayAnalyticsLogic } from './todayAnalyticsLogic'

/** Asks for a new name for a collection, or for a folder inside one. */
export function TodayAnalyticsRenameFolderDialog(): JSX.Element | null {
    const { renameFolderDialogPath } = useValues(todayAnalyticsLogic)
    if (!renameFolderDialogPath) {
        return null
    }
    // Keyed by the path, so the field starts from the current name each time the dialog opens.
    return <RenameFolderForm key={renameFolderDialogPath} path={renameFolderDialogPath} />
}

function RenameFolderForm({ path }: { path: string }): JSX.Element {
    const { renamingFolder, renameFolderError } = useValues(todayAnalyticsLogic)
    const { closeRenameFolder, renameFolder } = useActions(todayAnalyticsLogic)
    const segments = splitPath(path)
    const currentName = segments[segments.length - 1] ?? ''
    const isCollection = segments.length === 1
    const [name, setName] = useState(currentName)
    const trimmed = name.trim()
    const saving = !!renamingFolder

    return (
        <Credenza
            open
            onOpenChange={(open: boolean) => {
                if (!open && !saving) {
                    closeRenameFolder()
                }
            }}
        >
            <CredenzaContent data-attr="analytics-rename-folder-dialog">
                <form
                    className="contents"
                    onSubmit={(event) => {
                        event.preventDefault()
                        if (trimmed && !saving) {
                            renameFolder(path, trimmed, 'menu')
                        }
                    }}
                >
                    <CredenzaHeader>
                        <CredenzaTitle>{isCollection ? 'Rename collection' : 'Rename folder'}</CredenzaTitle>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <Field>
                            <FieldLabel htmlFor="analytics-rename-folder-name">Name</FieldLabel>
                            <Input
                                id="analytics-rename-folder-name"
                                autoFocus
                                value={name}
                                onChange={(event: React.ChangeEvent<HTMLInputElement>) => setName(event.target.value)}
                                data-attr="analytics-rename-folder-name"
                            />
                            {renameFolderError && <FieldError>{renameFolderError}</FieldError>}
                        </Field>
                    </CredenzaBody>
                    <CredenzaFooter>
                        <CredenzaClose
                            render={
                                <Button
                                    variant="outline"
                                    disabledReason={saving ? 'Wait for the rename to finish.' : undefined}
                                    data-attr="analytics-rename-folder-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={saving}
                            disabledReason={
                                !trimmed
                                    ? 'Enter a name.'
                                    : trimmed === currentName
                                      ? 'Change the name first.'
                                      : undefined
                            }
                            data-attr="analytics-rename-folder-save"
                        >
                            Rename
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
