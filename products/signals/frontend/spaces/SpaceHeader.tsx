import { useActions, useValues } from 'kea'
import { ChangeEvent, FormEvent, KeyboardEvent } from 'react'

import { IconCheck, IconExternal, IconPencil, IconX } from '@posthog/icons'
import { Button, Field, FieldError, Heading, Input, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SPACE_NAME_MAX_LENGTH } from './spaceErrors'
import { spaceLogic } from './spaceLogic'
import { captureSpaceLibraryOpened } from './spacesAnalytics'
import type { SpaceId } from './spaceTypes'
import { spaceCollectionLibraryUrl } from './spaceUrls'

export interface SpaceHeaderProps {
    spaceId: SpaceId
}

export function SpaceHeader({ spaceId }: SpaceHeaderProps): JSX.Element | null {
    const logic = spaceLogic({ spaceId })
    const { space, editingName, nameDraft, savingName, nameError } = useValues(logic)
    const { startEditingName, cancelEditingName, setNameDraft, saveName } = useActions(logic)

    if (!space) {
        return null
    }

    const handleRenameSubmit = (event: FormEvent<HTMLFormElement>): void => {
        event.preventDefault()
        saveName()
    }

    return (
        <header className="@container/space-header flex flex-col gap-3">
            <div className="flex flex-col gap-3 @min-[36rem]/space-header:flex-row @min-[36rem]/space-header:items-start @min-[36rem]/space-header:justify-between">
                <div className="min-w-0 flex-1">
                    {editingName ? (
                        <form onSubmit={handleRenameSubmit} className="flex flex-col gap-1.5">
                            <Field data-invalid={Boolean(nameError)}>
                                <div className="flex flex-wrap items-center gap-2">
                                    <Input
                                        autoFocus
                                        aria-label="Space name"
                                        aria-invalid={Boolean(nameError)}
                                        value={nameDraft}
                                        maxLength={SPACE_NAME_MAX_LENGTH}
                                        disabledReason={savingName ? 'Saving name' : undefined}
                                        onChange={(event: ChangeEvent<HTMLInputElement>) =>
                                            setNameDraft(event.target.value)
                                        }
                                        onKeyDown={(event: KeyboardEvent<HTMLInputElement>) => {
                                            if (event.key === 'Escape' && !savingName) {
                                                event.preventDefault()
                                                cancelEditingName()
                                            }
                                        }}
                                        className="min-w-0 max-w-sm flex-1"
                                        data-attr="inbox-space-rename-input"
                                    />
                                    <div className="flex shrink-0 items-center gap-1">
                                        <Button
                                            type="submit"
                                            size="icon"
                                            variant="primary"
                                            loading={savingName}
                                            aria-label="Save name"
                                            tooltip="Save name"
                                            data-attr="inbox-space-rename-save"
                                        >
                                            <IconCheck />
                                        </Button>
                                        <Button
                                            type="button"
                                            size="icon"
                                            variant="outline"
                                            disabledReason={savingName ? 'Saving name' : undefined}
                                            aria-label="Cancel rename"
                                            tooltip="Cancel rename"
                                            onClick={cancelEditingName}
                                            data-attr="inbox-space-rename-cancel"
                                        >
                                            <IconX />
                                        </Button>
                                    </div>
                                </div>
                                {nameError && <FieldError data-attr="inbox-space-rename-error">{nameError}</FieldError>}
                            </Field>
                        </form>
                    ) : (
                        <div className="flex min-w-0 items-center gap-1.5">
                            <Heading size="xl" render={<h1 className="m-0 min-w-0 truncate" />}>
                                {space.name}
                            </Heading>
                            <Button
                                type="button"
                                size="icon-sm"
                                variant="default"
                                aria-label="Rename space"
                                tooltip="Rename space"
                                className="shrink-0"
                                onClick={startEditingName}
                                data-attr="inbox-space-rename-start"
                            >
                                <IconPencil />
                            </Button>
                        </div>
                    )}
                </div>

                <Button
                    variant="outline"
                    nativeButton={false}
                    render={
                        <LinkPrimitive
                            to={spaceCollectionLibraryUrl(space.collection_path)}
                            onClick={() => captureSpaceLibraryOpened(space.id)}
                        />
                    }
                    className="shrink-0 self-start"
                    data-attr="inbox-space-open-library"
                >
                    Open collection in Library
                    <IconExternal />
                </Button>
            </div>

            {space.description && (
                <Text
                    size="sm"
                    variant="muted"
                    render={<p className="m-0 max-w-2xl whitespace-pre-line break-words" />}
                    data-attr="inbox-space-description"
                >
                    {space.description}
                </Text>
            )}
        </header>
    )
}
