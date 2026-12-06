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
    RadioGroup,
    RadioGroupItem,
    Textarea,
} from '@posthog/quill'

import { CreateSpaceCollectionField } from './CreateSpaceCollectionField'
import { type CreateSpaceMode, createSpaceLogic } from './createSpaceLogic'
import { SPACE_DESCRIPTION_MAX_LENGTH } from './spaceErrors'

export function CreateSpaceDialog(): JSX.Element {
    const {
        isOpen,
        mode,
        name,
        selectedCollectionId,
        description,
        submitting,
        nameError,
        collectionError,
        descriptionError,
        formError,
        adoptableCollections,
        collectionsPending,
        collectionsUnavailable,
    } = useValues(createSpaceLogic)
    const { closeDialog, setMode, setName, setSelectedCollectionId, setDescription, submitCreateSpace } =
        useActions(createSpaceLogic)

    const disabledReason = submitting ? 'Creating space' : undefined
    const submitDisabledReason =
        mode === 'existing' && !collectionsPending && adoptableCollections.length === 0
            ? 'No available collections to use'
            : undefined

    const handleSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        submitCreateSpace()
    }

    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !submitting) {
                    closeDialog()
                }
            }}
            disablePointerDismissal={submitting}
        >
            <CredenzaContent>
                <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col">
                    <CredenzaHeader>
                        <CredenzaTitle>New space</CredenzaTitle>
                        <CredenzaDescription>
                            A space attaches Self-driving goals, scouts, reports, and specs to a top-level collection.
                        </CredenzaDescription>
                    </CredenzaHeader>
                    <CredenzaBody>
                        <FieldGroup>
                            {formError && (
                                <Callout tone="destructive" role="alert" data-attr="inbox-space-create-error">
                                    <CalloutIcon />
                                    <CalloutContent>
                                        <CalloutDescription>{formError}</CalloutDescription>
                                    </CalloutContent>
                                </Callout>
                            )}

                            <Field>
                                <FieldLabel>Collection</FieldLabel>
                                <RadioGroup
                                    value={mode}
                                    onValueChange={(value) => {
                                        if (value === 'new' || value === 'existing') {
                                            setMode(value as CreateSpaceMode)
                                        }
                                    }}
                                    aria-label="Collection choice"
                                >
                                    <RadioGroupItem
                                        value="new"
                                        disabledReason={disabledReason}
                                        data-attr="inbox-space-create-mode-new"
                                    >
                                        Create a new collection
                                    </RadioGroupItem>
                                    <RadioGroupItem
                                        value="existing"
                                        disabledReason={disabledReason}
                                        data-attr="inbox-space-create-mode-existing"
                                    >
                                        Use an existing collection
                                    </RadioGroupItem>
                                </RadioGroup>
                            </Field>

                            <CreateSpaceCollectionField
                                mode={mode}
                                name={name}
                                nameError={nameError}
                                selectedCollectionId={selectedCollectionId}
                                collectionError={collectionError}
                                adoptableCollections={adoptableCollections}
                                collectionsPending={collectionsPending}
                                collectionsUnavailable={collectionsUnavailable}
                                submitting={submitting}
                                onNameChange={setName}
                                onSelectCollection={setSelectedCollectionId}
                            />

                            <Field data-invalid={Boolean(descriptionError)}>
                                <FieldLabel htmlFor="signals-space-description">
                                    What should be handled here?
                                </FieldLabel>
                                <Textarea
                                    id="signals-space-description"
                                    rows={3}
                                    placeholder="Describe the product area, user flows, or problems scouts should watch."
                                    value={description}
                                    maxLength={SPACE_DESCRIPTION_MAX_LENGTH}
                                    aria-invalid={Boolean(descriptionError)}
                                    disabledReason={disabledReason}
                                    onChange={(event: ChangeEvent<HTMLTextAreaElement>) =>
                                        setDescription(event.target.value)
                                    }
                                    data-attr="inbox-space-create-description"
                                />
                                {descriptionError ? (
                                    <FieldError data-attr="inbox-space-create-description-error">
                                        {descriptionError}
                                    </FieldError>
                                ) : (
                                    <FieldDescription>
                                        Scouts that run in this space read this to decide what belongs here.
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
                                    disabledReason={disabledReason}
                                    data-attr="inbox-space-create-cancel"
                                />
                            }
                        >
                            Cancel
                        </CredenzaClose>
                        <Button
                            type="submit"
                            variant="primary"
                            loading={submitting}
                            disabledReason={submitDisabledReason}
                            data-attr="inbox-space-create-submit"
                        >
                            Create space
                        </Button>
                    </CredenzaFooter>
                </form>
            </CredenzaContent>
        </Credenza>
    )
}
