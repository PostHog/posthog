import { useLayoutEffect, useState } from 'react'

import { IconChevronDown } from '@posthog/icons'
import { Input, Popover, PopoverContent, PopoverTrigger, Text, cn } from '@posthog/quill'

import { SceneDescription } from './SceneDescription'
import type { SceneNameEditing } from './useSceneNameEditing'

export interface QuillScenePageDescriptorProps {
    description: string
    markdown?: boolean
    canEdit?: boolean
    onChange?: (value: string) => void
    /** The title section owns the editing state, so the line stays while someone clears the text to retype it. */
    editing: SceneNameEditing
    renameDebounceMs?: number
    saveOnBlur?: boolean
    maxLength?: number
    isGeneratingMetadata?: boolean
}

// The line and its editor share one box (height, padding and a 1px border), so opening the editor moves nothing. The
// negative margin cancels the padding and border, so the text starts where the breadcrumb does.
const LINE_BOX = '-ms-1.75 h-6 rounded-md border px-1.5 text-xs leading-5.5'
const LINE_BUTTON = cn(
    LINE_BOX,
    'flex min-w-0 max-w-full items-center gap-1 border-transparent text-start text-muted-foreground',
    'hover:bg-fill-hover focus-visible:ring-2 focus-visible:ring-[var(--ring)] focus-visible:outline-none disabled:cursor-not-allowed'
)

/** Markdown syntax in a one-line preview reads as stray characters, so the preview drops it and keeps the words. */
function firstLineAsPlainText(text: string, markdown: boolean): string {
    const line =
        text
            .split('\n')
            .find((candidate) => candidate.trim())
            ?.trim() ?? ''
    if (!markdown) {
        return line
    }
    return line
        .replace(/^(#{1,6}\s+|>\s*|[-*+]\s+|\d+\.\s+)/, '')
        .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
        .replace(/(\*\*|__|~~|`|\*|_)(.+?)\1/g, '$2')
}

/**
 * Whether the element's text is cut off. Custom: CSS cannot tell when `truncate` hides text, so this compares the
 * text's full width with the width it gets, again whenever that width changes.
 */
function useIsTruncated(element: HTMLElement | null, text: string): boolean {
    const [truncated, setTruncated] = useState(false)
    useLayoutEffect(() => {
        if (!element) {
            return
        }
        const measure = (): void => setTruncated(element.scrollWidth > element.clientWidth)
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(element)
        return () => observer.disconnect()
    }, [element, text])
    return truncated
}

/**
 * The page-level descriptor on the second line of the consistent scene header. A one-line plain description that
 * fits edits in place, like the name. A longer, formatted or cut-off one shows its first line with a chevron, as quill's
 * Collapsible and Select do for "there is more", and a click opens the whole text in a popover, where people who can
 * edit it also edit it.
 */
export function QuillScenePageDescriptor({
    description,
    markdown = false,
    canEdit = false,
    onChange,
    editing,
    renameDebounceMs,
    saveOnBlur,
    maxLength,
    isGeneratingMetadata = false,
}: QuillScenePageDescriptorProps): JSX.Element {
    const text = description.trim()
    const editable = canEdit && !!onChange
    const preview = firstLineAsPlainText(text, markdown)
    // An input holds one line, so a description with more lines or with formatting edits in the popover instead.
    const oneLine = preview === text
    const [textElement, setTextElement] = useState<HTMLSpanElement | null>(null)
    const truncated = useIsTruncated(textElement, preview)
    const opensPopover = !oneLine || truncated

    if (editable && oneLine && editing.isEditing) {
        return (
            <div ref={editing.containerRef} onBlur={editing.blur} className="flex min-w-0 flex-1">
                <Input
                    aria-label="Description"
                    name="description"
                    value={editing.name ?? ''}
                    maxLength={maxLength}
                    readOnly={isGeneratingMetadata}
                    placeholder="Add a description"
                    onChange={(event: React.ChangeEvent<HTMLInputElement>) => editing.change(event.target.value)}
                    onKeyDown={(event: React.KeyboardEvent<HTMLInputElement>) => {
                        if (event.key === 'Enter') {
                            event.preventDefault()
                            editing.saveFromEnter(event.currentTarget.value)
                            event.currentTarget.blur()
                        } else if (event.key === 'Escape') {
                            event.preventDefault()
                            editing.cancel()
                        }
                    }}
                    autoFocus
                    data-attr="scene-page-descriptor-input"
                    className={cn(LINE_BOX, 'max-w-160 min-w-0 flex-1', isGeneratingMetadata && 'opacity-80')}
                />
            </div>
        )
    }

    // An empty description shows the editor's placeholder in the editor's color, so opening the editor changes nothing.
    if (editable && !opensPopover) {
        return (
            <button
                type="button"
                onClick={editing.startEditing}
                disabled={isGeneratingMetadata}
                title={
                    isGeneratingMetadata ? 'Finish generating before editing' : text ? 'Edit description' : undefined
                }
                data-attr="scene-page-descriptor-edit"
                className={cn(LINE_BUTTON, 'cursor-text')}
            >
                <span ref={setTextElement} className="truncate">
                    {text || 'Add a description'}
                </span>
            </button>
        )
    }

    if (!opensPopover) {
        return (
            <Text
                size="xs"
                variant="muted"
                render={<span />}
                className="flex min-w-0"
                data-attr="scene-page-descriptor"
            >
                <span ref={setTextElement} className="truncate">
                    {text}
                </span>
            </Text>
        )
    }

    return (
        <Popover>
            <PopoverTrigger
                render={
                    <button
                        type="button"
                        title={editable ? 'Edit description' : 'Show the full description'}
                        data-attr="scene-page-descriptor"
                        className={cn(LINE_BUTTON, 'cursor-pointer')}
                    />
                }
            >
                <span ref={setTextElement} className="truncate">
                    {preview}
                </span>
                <IconChevronDown className="size-3 shrink-0" aria-hidden />
            </PopoverTrigger>
            <PopoverContent align="start" className="w-md">
                <SceneDescription
                    description={description}
                    markdown={markdown}
                    canEdit={editable}
                    onChange={onChange}
                    renameDebounceMs={renameDebounceMs}
                    saveOnBlur={saveOnBlur}
                    maxLength={maxLength}
                    isGeneratingMetadata={isGeneratingMetadata}
                />
            </PopoverContent>
        </Popover>
    )
}
