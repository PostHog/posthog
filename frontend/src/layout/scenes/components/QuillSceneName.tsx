import type { ReactNode } from 'react'

import { IconSparkles } from '@posthog/icons'
import { Button, Input, SkeletonText, Tooltip, TooltipContent, TooltipTrigger, cn } from '@posthog/quill'

import { useNameErrorTooltip } from './useNameErrorTooltip'
import { useSceneNameEditing } from './useSceneNameEditing'

export interface QuillSceneNameProps {
    name?: string
    isLoading?: boolean
    onChange?: (value: string) => void
    canEdit?: boolean
    /** Keeps the field open, for a resource that has no name yet. */
    forceEdit?: boolean
    renameDebounceMs?: number
    saveOnBlur?: boolean
    onGenerateMetadata?: () => void
    isGeneratingMetadata?: boolean
    suffix?: ReactNode
    /** Shown after the open field, where `suffix` is hidden. */
    fieldSuffix?: ReactNode
    editDataAttr?: string
    /** Opens the field, marks it invalid and explains why in a tooltip shown on hover and focus. */
    error?: string
}

// The name and its editor share one box (height, padding and a 1px border), so opening the editor moves nothing. A long
// name tops out at 240px, and the field sizes to its text inside the same width, so editing moves nothing beside it.
const NAME_BOX = 'h-7 rounded-md border px-1.5 text-[length:var(--text-ui,0.8125rem)] leading-6.5 font-medium'

export function QuillSceneName({
    name: initialName,
    isLoading = false,
    onChange,
    canEdit = false,
    forceEdit = false,
    renameDebounceMs,
    saveOnBlur = false,
    onGenerateMetadata,
    isGeneratingMetadata = false,
    suffix,
    fieldSuffix,
    editDataAttr = 'scene-name-edit',
    error,
}: QuillSceneNameProps): JSX.Element {
    const { name, isEditing, containerRef, startEditing, change, blur, saveFromEnter, cancel } = useSceneNameEditing({
        name: initialName,
        isLoading,
        onChange,
        forceEdit,
        renameDebounceMs,
        saveOnBlur,
        isGeneratingMetadata,
        error,
    })
    const editable = !!onChange && canEdit
    const fieldOpen = editable && isEditing
    const errorTooltip = useNameErrorTooltip(error, fieldOpen)
    const label = name || <span className="text-muted-foreground">Unnamed</span>

    if (isLoading) {
        // Same height as the name, so switching between resources does not shift the bar.
        return (
            <div className="flex h-7 min-w-0 flex-1 items-center">
                <SkeletonText lines={1} className="w-60 max-w-full" />
            </div>
        )
    }

    if (fieldOpen) {
        return (
            <div
                ref={containerRef}
                onBlur={blur}
                className="flex min-w-0 flex-none items-center gap-1"
                data-attr="scene-name-edit-row"
            >
                {/* Always mounted, because wrapping the input only while there is an error remounts it and drops focus. */}
                <Tooltip open={errorTooltip.open} onOpenChange={errorTooltip.onOpenChange}>
                    <TooltipTrigger
                        render={
                            <Input
                                aria-label="Name"
                                {...errorTooltip.inputProps}
                                name="name"
                                value={name || ''}
                                readOnly={isGeneratingMetadata}
                                placeholder="Enter name"
                                onChange={(event: React.ChangeEvent<HTMLInputElement>) => change(event.target.value)}
                                onKeyDown={(event: React.KeyboardEvent<HTMLInputElement>) => {
                                    if (event.key === 'Enter') {
                                        event.preventDefault()
                                        saveFromEnter(event.currentTarget.value)
                                        if (!forceEdit) {
                                            event.currentTarget.blur()
                                        }
                                    } else if (event.key === 'Escape') {
                                        event.preventDefault()
                                        cancel()
                                    }
                                }}
                                autoFocus={!forceEdit}
                                data-attr="scene-title-textarea"
                                className={cn(
                                    NAME_BOX,
                                    'w-auto max-w-60 min-w-35 flex-none [field-sizing:content]',
                                    isGeneratingMetadata && 'opacity-80'
                                )}
                            />
                        }
                    />
                    <TooltipContent side="bottom">{error}</TooltipContent>
                </Tooltip>
                <span id={errorTooltip.errorId} className="sr-only">
                    {error}
                </span>
                {onGenerateMetadata && (
                    <Tooltip>
                        <TooltipTrigger
                            render={
                                <Button
                                    variant="outline"
                                    size="icon-sm"
                                    aria-label="Generate name and description"
                                    disabled={isGeneratingMetadata}
                                    onClick={onGenerateMetadata}
                                />
                            }
                        >
                            <IconSparkles />
                        </TooltipTrigger>
                        <TooltipContent>
                            {isGeneratingMetadata ? 'Thinking...' : 'Generate name and description'}
                        </TooltipContent>
                    </Tooltip>
                )}
                {fieldSuffix}
            </div>
        )
    }

    return (
        <div data-attr="scene-name" className="flex min-w-0 items-center gap-1">
            {editable ? (
                // Clip, or the button padding spills under the suffix when a crowded row shrinks the heading.
                <h1 className="m-0 flex max-w-60 min-w-0 overflow-hidden">
                    <button
                        type="button"
                        onClick={startEditing}
                        disabled={isGeneratingMetadata}
                        title={isGeneratingMetadata ? 'Finish generating before editing' : 'Edit name'}
                        data-attr={editDataAttr}
                        className={cn(
                            NAME_BOX,
                            'min-w-0 cursor-text truncate border-transparent text-start text-foreground',
                            'hover:bg-fill-hover focus-visible:ring-2 focus-visible:ring-[var(--ring)] focus-visible:ring-inset focus-visible:outline-none disabled:cursor-not-allowed'
                        )}
                    >
                        {label}
                    </button>
                </h1>
            ) : (
                <h1 className={cn(NAME_BOX, 'm-0 max-w-60 min-w-0 truncate border-transparent text-foreground')}>
                    {label}
                </h1>
            )}
            {suffix}
        </div>
    )
}
