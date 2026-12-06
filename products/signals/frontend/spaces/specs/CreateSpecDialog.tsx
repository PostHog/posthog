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
    Input,
    Textarea,
} from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import { SPEC_TITLE_MAX_LENGTH } from './specUtils'

export interface CreateSpecDialogProps {
    spaceId: SpaceId
}

export function CreateSpecDialog({ spaceId }: CreateSpecDialogProps): JSX.Element {
    const logic = spaceSpecsLogic({ spaceId })
    const {
        createDialogOpen,
        draftTitle,
        draftBody,
        creatingSpec,
        createTitleError,
        createBodyError,
        createFormError,
    } = useValues(logic)
    const { closeCreateDialog, setDraftTitle, setDraftBody, submitCreateSpec } = useActions(logic)

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        submitCreateSpec()
    }

    return (
        <Credenza
            open={createDialogOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !creatingSpec) {
                    closeCreateDialog()
                }
            }}
            disablePointerDismissal={creatingSpec}
        >
            <CredenzaContent data-attr="inbox-space-spec-create-dialog">
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>New spec</CredenzaTitle>
                        <CredenzaDescription>
                            Creates a draft spec in this space. You can edit its body in the notebook afterward.
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <FieldGroup>
                            {createFormError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-space-spec-create-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{createFormError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            <Field data-invalid={Boolean(createTitleError)}>
                                <FieldLabel htmlFor="signals-space-spec-title">Title</FieldLabel>
                                <Input
                                    id="signals-space-spec-title"
                                    autoFocus
                                    placeholder="e.g. Retry failed card payments with exponential backoff"
                                    value={draftTitle}
                                    maxLength={SPEC_TITLE_MAX_LENGTH}
                                    aria-invalid={Boolean(createTitleError)}
                                    disabledReason={creatingSpec ? 'Creating spec' : undefined}
                                    onChange={(event: ChangeEvent<HTMLInputElement>) =>
                                        setDraftTitle(event.target.value)
                                    }
                                    data-attr="inbox-space-spec-create-title"
                                />
                                {createTitleError && (
                                    <FieldError data-attr="inbox-space-spec-create-title-error">
                                        {createTitleError}
                                    </FieldError>
                                )}
                            </Field>

                            <Field data-invalid={Boolean(createBodyError)}>
                                <FieldLabel htmlFor="signals-space-spec-body">Body</FieldLabel>
                                <Textarea
                                    id="signals-space-spec-body"
                                    rows={8}
                                    placeholder="Describe the problem, expected behavior, and links to supporting reports or insights."
                                    value={draftBody}
                                    aria-invalid={Boolean(createBodyError)}
                                    disabledReason={creatingSpec ? 'Creating spec' : undefined}
                                    onChange={(event: ChangeEvent<HTMLTextAreaElement>) =>
                                        setDraftBody(event.target.value)
                                    }
                                    data-attr="inbox-space-spec-create-body"
                                />
                                {createBodyError ? (
                                    <FieldError data-attr="inbox-space-spec-create-body-error">
                                        {createBodyError}
                                    </FieldError>
                                ) : (
                                    <FieldDescription>
                                        Markdown supported. Link to insights, flags, or reports with their PostHog URLs.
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
                                    disabledReason={creatingSpec ? 'Creating spec' : undefined}
                                    data-attr="inbox-space-spec-create-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={creatingSpec}
                            data-attr="inbox-space-spec-create-submit"
                        >
                            Create spec
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
