import { ChangeEvent } from 'react'

import {
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    Input,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
    Text,
} from '@posthog/quill'

import type { FileSystemApi } from '~/generated/core/api.schemas'

import type { CreateSpaceMode } from './createSpaceLogic'
import { collectionDisplayName, SPACE_NAME_MAX_LENGTH } from './spaceErrors'

export interface CreateSpaceCollectionFieldProps {
    mode: CreateSpaceMode
    name: string
    nameError: string | null
    selectedCollectionId: string | null
    collectionError: string | null
    adoptableCollections: FileSystemApi[]
    collectionsPending: boolean
    collectionsUnavailable: boolean
    submitting: boolean
    onNameChange: (name: string) => void
    onSelectCollection: (collectionId: string | null) => void
}

export function CreateSpaceCollectionField({
    mode,
    name,
    nameError,
    selectedCollectionId,
    collectionError,
    adoptableCollections,
    collectionsPending,
    collectionsUnavailable,
    submitting,
    onNameChange,
    onSelectCollection,
}: CreateSpaceCollectionFieldProps): JSX.Element {
    const disabledReason = submitting ? 'Creating space' : undefined

    if (mode === 'new') {
        return (
            <Field data-invalid={Boolean(nameError)}>
                <FieldLabel htmlFor="signals-space-name">Name</FieldLabel>
                <Input
                    id="signals-space-name"
                    autoFocus
                    placeholder="e.g. Checkout"
                    value={name}
                    maxLength={SPACE_NAME_MAX_LENGTH}
                    aria-invalid={Boolean(nameError)}
                    disabledReason={disabledReason}
                    onChange={(event: ChangeEvent<HTMLInputElement>) => onNameChange(event.target.value)}
                    data-attr="inbox-space-create-name"
                />
                {nameError ? (
                    <FieldError data-attr="inbox-space-create-name-error">{nameError}</FieldError>
                ) : (
                    <FieldDescription>Creates a top-level collection with this name in your Library.</FieldDescription>
                )}
            </Field>
        )
    }

    const selectedCollection = adoptableCollections.find((entry) => entry.id === selectedCollectionId) ?? null

    const renderCollectionControl = (): JSX.Element => {
        if (collectionsPending) {
            return <Skeleton className="h-9 w-full rounded-md" />
        }
        if (collectionsUnavailable) {
            return (
                <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                    Couldn’t load collections. Switch to a new collection or reopen this dialog to try again.
                </Text>
            )
        }
        if (adoptableCollections.length === 0) {
            return (
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    Every top-level collection already has a space, or none exist yet. Create a new collection instead.
                </Text>
            )
        }
        return (
            <Select
                value={selectedCollectionId ?? ''}
                onValueChange={(value) => onSelectCollection(value ? String(value) : null)}
            >
                <SelectTrigger
                    id="signals-space-collection"
                    aria-invalid={Boolean(collectionError)}
                    disabledReason={disabledReason}
                    data-attr="inbox-space-create-collection"
                >
                    <SelectValue placeholder="Choose a collection">
                        {selectedCollection ? collectionDisplayName(selectedCollection.path) : 'Choose a collection'}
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
        )
    }

    return (
        <Field data-invalid={Boolean(collectionError)}>
            <FieldLabel htmlFor="signals-space-collection">Existing collection</FieldLabel>
            {renderCollectionControl()}
            {collectionError && (
                <FieldError data-attr="inbox-space-create-collection-error">{collectionError}</FieldError>
            )}
        </Field>
    )
}
