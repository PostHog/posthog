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
    RadioGroup,
    RadioGroupItem,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
    Text,
    Textarea,
} from '@posthog/quill'

import { type CreateSpaceMode, createSpaceLogic } from './createSpaceLogic'
import { collectionDisplayName, SPACE_DESCRIPTION_MAX_LENGTH, SPACE_NAME_MAX_LENGTH } from './spaceErrors'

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

    const selectedCollection = adoptableCollections.find((entry) => entry.id === selectedCollectionId) ?? null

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
                                        disabledReason={submitting ? 'Creating space' : undefined}
                                        data-attr="inbox-space-create-mode-new"
                                    >
                                        Create a new collection
                                    </RadioGroupItem>
                                    <RadioGroupItem
                                        value="existing"
                                        disabledReason={submitting ? 'Creating space' : undefined}
                                        data-attr="inbox-space-create-mode-existing"
                                    >
                                        Use an existing collection
                                    </RadioGroupItem>
                                </RadioGroup>
                            </Field>

                            {mode === 'new' ? (
                                <Field data-invalid={Boolean(nameError)}>
                                    <FieldLabel htmlFor="signals-space-name">Name</FieldLabel>
                                    <Input
                                        id="signals-space-name"
                                        autoFocus
                                        placeholder="e.g. Checkout"
                                        value={name}
                                        maxLength={SPACE_NAME_MAX_LENGTH}
                                        aria-invalid={Boolean(nameError)}
                                        disabledReason={submitting ? 'Creating space' : undefined}
                                        onChange={(event: ChangeEvent<HTMLInputElement>) => setName(event.target.value)}
                                        data-attr="inbox-space-create-name"
                                    />
                                    {nameError ? (
                                        <FieldError data-attr="inbox-space-create-name-error">{nameError}</FieldError>
                                    ) : (
                                        <FieldDescription>
                                            Creates a top-level collection with this name in your Library.
                                        </FieldDescription>
                                    )}
                                </Field>
                            ) : (
                                <Field data-invalid={Boolean(collectionError)}>
                                    <FieldLabel htmlFor="signals-space-collection">Existing collection</FieldLabel>
                                    {collectionsPending ? (
                                        <Skeleton className="h-9 w-full rounded-md" />
                                    ) : collectionsUnavailable ? (
                                        <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                                            Couldn’t load collections. Switch to a new collection or reopen this dialog
                                            to try again.
                                        </Text>
                                    ) : adoptableCollections.length === 0 ? (
                                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                            Every top-level collection already has a space, or none exist yet. Create a
                                            new collection instead.
                                        </Text>
                                    ) : (
                                        <Select
                                            value={selectedCollectionId ?? ''}
                                            onValueChange={(value) =>
                                                setSelectedCollectionId(value ? String(value) : null)
                                            }
                                        >
                                            <SelectTrigger
                                                id="signals-space-collection"
                                                aria-invalid={Boolean(collectionError)}
                                                disabledReason={submitting ? 'Creating space' : undefined}
                                                data-attr="inbox-space-create-collection"
                                            >
                                                <SelectValue placeholder="Choose a collection">
                                                    {selectedCollection
                                                        ? collectionDisplayName(selectedCollection.path)
                                                        : 'Choose a collection'}
                                                </SelectValue>
                                            </SelectTrigger>
                                            <SelectContent>
                                                {adoptableCollections.map((entry) => (
                                                    <SelectItem key={entry.id} value={entry.id}>
                                                        {collectionDisplayName(entry.path)}
                                                    </SelectItem>
                                                ))}
                                            </SelectContent>
                                        </Select>
                                    )}
                                    {collectionError && (
                                        <FieldError data-attr="inbox-space-create-collection-error">
                                            {collectionError}
                                        </FieldError>
                                    )}
                                </Field>
                            )}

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
                                    disabledReason={submitting ? 'Creating space' : undefined}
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
                                    disabledReason={submitting ? 'Creating space' : undefined}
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
                            disabledReason={
                                mode === 'existing' && !collectionsPending && adoptableCollections.length === 0
                                    ? 'No available collections to use'
                                    : undefined
                            }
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
