import * as React from 'react'

import { cn, InputGroup, InputGroupAddon, Toolbar } from '@posthog/quill-primitives'

type ComposerTone = 'default' | 'warning' | 'success'

const Composer = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function Composer(
    { className, ...props },
    ref
) {
    return <div ref={ref} data-quill data-slot="composer" className={cn('flex flex-col gap-2', className)} {...props} />
})

type ComposerInputProps = React.ComponentProps<typeof InputGroup> & {
    /** Tints the frame for a message that is not a plain reply: `warning` for a private note, `success` for a draft. */
    tone?: ComposerTone
}

/** The bordered frame around the header, the field and the toolbar. It draws one focus ring around all three. */
const ComposerInput = React.forwardRef<HTMLDivElement, ComposerInputProps>(function ComposerInput(
    { className, tone = 'default', ...props },
    ref
) {
    return (
        <InputGroup
            ref={ref}
            data-slot="composer-input"
            data-tone={tone}
            className={cn(
                'h-auto flex-col items-stretch',
                // A primary button sits close to the frame's corner, so a tighter radius follows the outline.
                '[&_.quill-button--variant-primary]:[--quill-button-radius:var(--radius-xs)]',
                'data-[tone=warning]:border-warning-foreground/40 data-[tone=warning]:bg-warning',
                'data-[tone=success]:border-success-foreground/40 data-[tone=success]:bg-success',
                className
            )}
            {...props}
        />
    )
})

const ComposerHeader = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerHeader(
    { className, ...props },
    ref
) {
    return (
        <InputGroupAddon
            ref={ref}
            align="block-start"
            data-slot="composer-header"
            className={cn('w-full min-w-0 gap-2 border-b border-border pb-2 text-xs', className)}
            {...props}
        />
    )
})

/**
 * Holds the field: a rich text editor, or a textarea. The caller sets the editor's own padding and height,
 * because the frame's control padding only reaches quill's own inputs.
 */
const ComposerContent = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerContent(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="composer-content"
            className={cn('w-full min-w-0 cursor-text text-[length:var(--text-ui,0.8125rem)]', className)}
            {...props}
        />
    )
})

type ComposerToolbarProps = React.ComponentProps<typeof Toolbar> & {
    /** `top` sits above the field, for formatting. `bottom` sits under it, for attachments and the send button. */
    placement?: 'top' | 'bottom'
}

/**
 * A row of buttons inside the frame. It is a `Toolbar`: one tab stop, with arrow keys between its
 * buttons. Fill it with `ToolbarButton`, `ToolbarGroup` and `ToolbarSeparator`.
 */
const ComposerToolbar = React.forwardRef<React.ComponentRef<typeof Toolbar>, ComposerToolbarProps>(
    function ComposerToolbar({ className, placement = 'bottom', ...props }, ref) {
        return (
            <InputGroupAddon
                align={placement === 'top' ? 'block-start' : 'block-end'}
                className={cn('px-1', placement === 'top' ? 'pt-1' : 'pb-1')}
            >
                <Toolbar
                    ref={ref}
                    data-slot="composer-toolbar"
                    data-placement={placement}
                    className={cn('w-full', className)}
                    {...props}
                />
            </InputGroupAddon>
        )
    }
)

const ComposerToolbarEnd = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerToolbarEnd(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="composer-toolbar-end"
            className={cn('ms-auto flex items-center gap-0.5', className)}
            {...props}
        />
    )
})

/** Options under the frame, such as a private-note checkbox. Put `ComposerFooterStart` and `ComposerFooterEnd` inside. */
const ComposerFooter = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerFooter(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="composer-footer"
            className={cn('flex flex-wrap items-center justify-between gap-2', className)}
            {...props}
        />
    )
})

const ComposerFooterStart = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerFooterStart(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="composer-footer-start"
            className={cn('flex min-w-0 flex-wrap items-center gap-2', className)}
            {...props}
        />
    )
})

/** Settings that change how the message sends, such as draft mode. Stays on the end when the footer wraps. */
const ComposerFooterEnd = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ComposerFooterEnd(
    { className, ...props },
    ref
) {
    return (
        <div
            ref={ref}
            data-slot="composer-footer-end"
            className={cn('ms-auto flex flex-wrap items-center justify-end gap-2', className)}
            {...props}
        />
    )
})

export {
    Composer,
    ComposerContent,
    ComposerFooter,
    ComposerFooterEnd,
    ComposerFooterStart,
    ComposerHeader,
    ComposerInput,
    ComposerToolbar,
    ComposerToolbarEnd,
    type ComposerInputProps,
    type ComposerToolbarProps,
    type ComposerTone,
}
