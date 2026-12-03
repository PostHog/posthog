import { useId, useState } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldLabel,
    Input,
} from '@posthog/quill'

interface QuillSaveCohortModalProps {
    onSave: (title: string) => void
    onCancel: () => void
    isOpen: boolean
}

/** Quill version of `SaveCohortModal`, which the quill persons modal opens from "Save as cohort…". */
export function QuillSaveCohortModal({ onSave, onCancel, isOpen }: QuillSaveCohortModalProps): JSX.Element {
    const inputId = useId()
    const [cohortTitle, setCohortTitle] = useState('')
    const save = (): void => {
        onSave(cohortTitle)
        setCohortTitle('')
    }

    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open) => {
                if (!open) {
                    onCancel()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-128">
                <CredenzaHeader>
                    <CredenzaTitle>New cohort</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody>
                    <form
                        id="persons-modal-save-cohort-form"
                        onSubmit={(event) => {
                            event.preventDefault()
                            if (cohortTitle) {
                                save()
                            }
                        }}
                    >
                        <Field>
                            <FieldLabel htmlFor={inputId}>Name</FieldLabel>
                            <Input
                                id={inputId}
                                autoFocus
                                placeholder="Cohort name..."
                                value={cohortTitle}
                                onChange={(event: React.ChangeEvent<HTMLInputElement>) =>
                                    setCohortTitle(event.target.value)
                                }
                                data-attr="cohort-name"
                            />
                        </Field>
                    </form>
                </CredenzaBody>
                <CredenzaFooter>
                    <Button variant="outline" onClick={onCancel}>
                        Cancel
                    </Button>
                    <Button
                        variant="primary"
                        type="submit"
                        form="persons-modal-save-cohort-form"
                        disabledReason={!cohortTitle ? 'Please add a title to your cohort' : undefined}
                    >
                        Save
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
