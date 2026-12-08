import * as React from 'react'

import { Button, cn, Input } from '@posthog/quill-primitives'

export interface EditableTextProps {
    value: string
    onSave?: (value: string) => void
    'aria-label': string
    placeholder?: string
    size?: 'default' | 'sm'
    maxLength?: number
    disabledReason?: string | null
    forceEdit?: boolean
    saveOnBlur?: boolean
    render?: React.ReactElement<{ className?: string; children?: React.ReactNode }>
    className?: string
    'data-attr'?: string
}

// The text and its field share one box (height, padding and a 1px border), so opening the field moves nothing.
const BOX = 'rounded-md border px-1.5'
const SIZE_CLASSES = {
    default: 'h-7 text-[length:var(--text-ui,0.8125rem)] leading-6.5 font-medium text-foreground',
    sm: 'h-6 text-xs leading-5.5 font-normal text-muted-foreground',
}
const MAX_WIDTH = { default: 'max-w-60', sm: 'max-w-160' }

export function EditableText({
    value,
    onSave,
    'aria-label': ariaLabel,
    placeholder,
    size = 'default',
    maxLength,
    disabledReason,
    forceEdit = false,
    saveOnBlur = true,
    render,
    className,
    'data-attr': dataAttr,
}: EditableTextProps): React.ReactElement {
    const [editing, setEditing] = React.useState(false)
    const [draft, setDraft] = React.useState(value)
    // Enter and Escape settle the field before it loses focus, so the blur that follows must not save a second time.
    const settledRef = React.useRef(false)
    // Enter and Escape close the field from the keyboard, so focus goes back to the text instead of the page body.
    const refocusRef = React.useRef(false)
    const buttonRef = React.useRef<HTMLButtonElement>(null)
    const hintId = React.useId()
    const canEdit = !!onSave && !disabledReason
    const fieldOpen = canEdit && (editing || forceEdit)

    // A field closed by a new disabled reason drops its draft, so it does not reopen and take focus when the reason
    // clears.
    React.useLayoutEffect(() => {
        if (!canEdit) {
            setEditing(false)
        }
    }, [canEdit])

    React.useLayoutEffect(() => {
        if (!fieldOpen && refocusRef.current) {
            refocusRef.current = false
            buttonRef.current?.focus()
        }
    }, [fieldOpen])

    const open = (): void => {
        settledRef.current = false
        setDraft(value)
        setEditing(true)
    }
    const settle = (next: string | null): void => {
        settledRef.current = true
        const trimmed = next?.trim()
        if (trimmed !== undefined && trimmed !== value.trim()) {
            onSave?.(trimmed)
        }
        if (next === null) {
            setDraft(value)
        }
        setEditing(false)
    }

    if (fieldOpen) {
        const field = (
            <Input
                size="sm"
                aria-label={ariaLabel}
                value={draft}
                maxLength={maxLength}
                placeholder={placeholder}
                onChange={(event: React.ChangeEvent<HTMLInputElement>) => {
                    settledRef.current = false
                    setDraft(event.target.value)
                }}
                onBlur={() => {
                    if (!settledRef.current) {
                        settle(saveOnBlur ? draft : null)
                    }
                }}
                onKeyDown={(event: React.KeyboardEvent<HTMLInputElement>) => {
                    // This Enter or Escape belongs to an input method that is composing text, such as Japanese.
                    if (event.nativeEvent.isComposing || event.keyCode === 229) {
                        return
                    }
                    if (event.key === 'Enter') {
                        event.preventDefault()
                        refocusRef.current = !forceEdit
                        settle(event.currentTarget.value)
                        if (!forceEdit) {
                            event.currentTarget.blur()
                        }
                    } else if (event.key === 'Escape') {
                        event.preventDefault()
                        // Escape closes only the field, not a dialog or popover around it.
                        event.stopPropagation()
                        refocusRef.current = !forceEdit
                        settle(null)
                    }
                }}
                autoFocus={!forceEdit}
                data-attr={dataAttr ? `${dataAttr}-input` : undefined}
                className={cn(BOX, SIZE_CLASSES[size], MAX_WIDTH[size], 'w-auto min-w-35 [field-sizing:content]')}
            />
        )
        // The field stays in the render element, so a page name is still the page's heading while it is edited.
        const editingClasses = cn('m-0 flex min-w-0', MAX_WIDTH[size], className)
        if (render) {
            return React.cloneElement(
                render,
                {
                    className: cn(editingClasses, render.props.className),
                    'data-slot': 'editable-text',
                    'data-editing': '',
                } as object,
                field
            )
        }
        return (
            <span data-slot="editable-text" data-editing="" className={editingClasses}>
                {field}
            </span>
        )
    }

    const text = value || placeholder || ariaLabel
    const boxClasses = cn(BOX, SIZE_CLASSES[size], 'block min-w-0 truncate border-transparent text-start')
    let content: React.ReactNode = <span className={boxClasses}>{text}</span>

    if (onSave) {
        content = (
            <Button
                ref={buttonRef}
                size={size}
                onClick={open}
                disabledReason={disabledReason}
                aria-describedby={hintId}
                data-attr={dataAttr}
                className={cn(
                    boxClasses,
                    // The box keeps its transparent border so the text lines up with the field, and the wrapper clips
                    // anything outside the box. So focus colors the border and draws Button's halo inside it. Pressing
                    // does not dip the box, and a disabled name keeps full strength, because it is the page's title.
                    'shrink cursor-text focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/30 focus-visible:ring-inset active:translate-none aria-disabled:cursor-not-allowed aria-disabled:opacity-100',
                    !value && 'text-muted-foreground'
                )}
            >
                {text}
            </Button>
        )
        // The hint sits beside the button, not in it, so a heading's text is still only the name. It is hidden, so
        // only the button's description reads it. `aria-description` would say the same, but fewer screen readers
        // support it.
        content = (
            <>
                {content}
                <span id={hintId} hidden>
                    Edit {ariaLabel}
                </span>
            </>
        )
    }

    // Clip, so the box's padding does not spill under a neighbor when a crowded row shrinks the text.
    const wrapperClasses = cn('m-0 flex min-w-0 overflow-hidden', MAX_WIDTH[size], className)
    if (render) {
        return React.cloneElement(
            render,
            { className: cn(wrapperClasses, render.props.className), 'data-slot': 'editable-text' } as object,
            content
        )
    }
    return (
        <span data-slot="editable-text" className={wrapperClasses}>
            {content}
        </span>
    )
}
