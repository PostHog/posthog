import { Toolbar as ToolbarPrimitive } from '@base-ui/react/toolbar'
import * as React from 'react'

import { Button, type ButtonProps } from './button'
import { cn } from './lib/utils'
import { Separator } from './separator'
import { hasTooltipContent } from './with-tooltip'

/**
 * A row of controls that is one tab stop. Arrow keys move between its buttons, including buttons
 * that open a menu or popover, so a keyboard user crosses a long row in one step.
 */
const Toolbar = React.forwardRef<React.ComponentRef<typeof ToolbarPrimitive.Root>, ToolbarPrimitive.Root.Props>(
    function Toolbar({ className, ...props }, ref) {
        return (
            <ToolbarPrimitive.Root
                ref={ref}
                data-quill
                data-slot="toolbar"
                className={cn('flex min-w-0 flex-wrap items-center gap-0.5', className)}
                {...props}
            />
        )
    }
)

type ToolbarButtonProps = ButtonProps & {
    /** Makes it a toggle for a state that stays on, such as bold: sets `aria-pressed` and the selected fill. */
    pressed?: boolean
}

/** A `Button` that joins the toolbar's arrow-key focus. Takes every Button prop, `tooltip` and `disabledReason` included. */
const ToolbarButton = React.forwardRef<HTMLButtonElement, ToolbarButtonProps>(function ToolbarButton(
    { pressed, ...props },
    ref
) {
    // The toolbar item writes its own aria-disabled over the Button's, so it has to know the Button is disabled.
    const disabled = !!props.disabled || !!props.loading || hasTooltipContent(props.disabledReason)
    return (
        <ToolbarPrimitive.Button
            ref={ref}
            data-slot="toolbar-button"
            disabled={disabled}
            render={<Button aria-pressed={pressed} {...props} />}
        />
    )
})

/**
 * Keeps related buttons together so the row wraps around them as one. For a split button, pass
 * `render={<ButtonGroup />}` and put a `ButtonGroupSeparator` between the two buttons.
 */
const ToolbarGroup = React.forwardRef<React.ComponentRef<typeof ToolbarPrimitive.Group>, ToolbarPrimitive.Group.Props>(
    function ToolbarGroup({ className, render, ...props }, ref) {
        return (
            <ToolbarPrimitive.Group
                ref={ref}
                data-slot="toolbar-group"
                render={render}
                // A rendered ButtonGroup joins its buttons itself, so the gap only applies to a plain group.
                className={cn(!render && 'flex items-center gap-0.5', className)}
                {...props}
            />
        )
    }
)

const ToolbarSeparator = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function ToolbarSeparator(
    { className, ...props },
    ref
) {
    return (
        <ToolbarPrimitive.Separator
            ref={ref}
            data-slot="toolbar-separator"
            render={<Separator orientation="vertical" className={cn('mx-1 h-4 self-center', className)} {...props} />}
        />
    )
})

export { Toolbar, ToolbarButton, ToolbarGroup, ToolbarSeparator, type ToolbarButtonProps }
