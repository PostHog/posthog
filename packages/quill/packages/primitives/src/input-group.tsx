import './input-group.css'

import { NumberField } from '@base-ui/react/number-field'
import { cva, type VariantProps } from 'class-variance-authority'
import * as React from 'react'

import { Button } from './button'
import { Input } from './input'
import { cn } from './lib/utils'
import { Textarea } from './textarea'

const InputGroup = React.forwardRef<
    HTMLDivElement,
    React.ComponentProps<'div'> & {
        /** `sm` matches a default-size Button, for a field that shares a row with buttons. */
        size?: 'default' | 'sm'
    }
>(({ className, size = 'default', ...props }, ref) => {
    return (
        <div
            ref={ref}
            data-quill
            data-slot="input-group"
            data-size={size}
            role="group"
            className={cn(
                'quill-input-group group/input-group flex items-center',
                size === 'sm' && 'quill-input-group--size-sm',
                className
            )}
            {...props}
        />
    )
})
InputGroup.displayName = 'InputGroup'

const inputGroupAddonVariants = cva(
    'quill-input-group__addon group/input-group-addon empty:hidden flex h-auto items-center justify-center gap-1 select-none whitespace-nowrap',
    {
        variants: {
            align: {
                'inline-start': 'quill-input-group__addon--align-inline-start',
                'inline-end': 'quill-input-group__addon--align-inline-end',
                'block-start': 'quill-input-group__addon--align-block-start justify-start',
                'block-end': 'quill-input-group__addon--align-block-end justify-start',
            },
        },
        defaultVariants: {
            align: 'inline-start',
        },
    }
)

const InputGroupAddon = React.forwardRef<
    HTMLDivElement,
    React.ComponentProps<'div'> & VariantProps<typeof inputGroupAddonVariants>
>(function InputGroupAddon({ className, align = 'inline-start', ...props }, ref) {
    return (
        <div
            ref={ref}
            role="group"
            data-slot="input-group-addon"
            data-align={align}
            className={cn(inputGroupAddonVariants({ align }), className)}
            onClick={(e) => {
                // React bubbles clicks from a portaled popup opened here, such as an emoji picker, so ignore anything
                // outside the addon's own DOM or the click would pull focus out of that popup.
                if (!e.currentTarget.contains(e.target as Node) || (e.target as HTMLElement).closest('button')) {
                    return
                }
                // A rich text editor is a contenteditable, not an input, but it is the group's control all the same.
                e.currentTarget.parentElement
                    ?.querySelector<HTMLElement>(
                        "[data-slot='input-group-control'], [contenteditable='true'], input:not([type='hidden'], [type='file'])"
                    )
                    ?.focus()
            }}
            {...props}
        />
    )
})

const inputGroupButtonVariants = cva('quill-input-group__button flex items-center gap-2', {
    variants: {
        size: {
            xs: 'quill-input-group__button--size-xs',
            sm: 'quill-input-group__button--size-sm',
            'icon-xs': 'quill-input-group__button--size-icon-xs',
            'icon-sm': 'quill-input-group__button--size-icon-sm',
        },
    },
    defaultVariants: {
        size: 'xs',
    },
})

const InputGroupButton = React.forwardRef<
    HTMLButtonElement,
    Omit<React.ComponentProps<typeof Button>, 'size' | 'type'> &
        VariantProps<typeof inputGroupButtonVariants> & {
            type?: 'button' | 'submit' | 'reset'
        }
>(({ className, type = 'button', variant, size = 'sm', ...props }, ref) => {
    return (
        <Button
            ref={ref}
            type={type}
            data-size={size}
            variant={variant}
            className={cn(inputGroupButtonVariants({ size }), className)}
            {...props}
        />
    )
})
InputGroupButton.displayName = 'InputGroupButton'

const InputGroupText = React.forwardRef<HTMLSpanElement, React.ComponentProps<'span'>>(function InputGroupText(
    { className, ...props },
    ref
) {
    return <span ref={ref} className={cn('quill-input-group__text flex items-end gap-2', className)} {...props} />
})

type InputGroupInputProps = Omit<React.ComponentProps<'input'>, 'size' | 'placeholder'> & {
    /**
     * A string is the native placeholder. A node renders in the input's own box, so it starts where the
     * caret sits, and can hold markup or animation a native placeholder cannot. It is visual only, so give
     * the input an `aria-label` too.
     */
    placeholder?: React.ReactNode
    /** Disables the field and says why in a tooltip. Takes the place of `disabled` while set. */
    disabledReason?: React.ReactNode
}

// The input always sits in the field, whatever the placeholder is, so changing the placeholder never
// remounts the input and drops its focus.
const InputGroupInput = React.forwardRef<HTMLInputElement, InputGroupInputProps>(
    ({ className, placeholder, ...props }, ref) => {
        const nativePlaceholder = typeof placeholder === 'string' ? placeholder : undefined
        const richPlaceholder = placeholder != null && nativePlaceholder === undefined ? placeholder : null
        return (
            <span data-slot="input-group-field" className="quill-input-group__field">
                <Input
                    ref={ref}
                    data-slot="input-group-control"
                    className={cn('quill-input-group__control', className)}
                    // `:placeholder-shown` needs a native placeholder, so a rich one sets a blank string.
                    placeholder={richPlaceholder ? ' ' : nativePlaceholder}
                    {...props}
                />
                {richPlaceholder && (
                    <span aria-hidden className="quill-input-group__placeholder">
                        {richPlaceholder}
                    </span>
                )}
            </span>
        )
    }
)
InputGroupInput.displayName = 'InputGroupInput'

type InputGroupTextareaProps = React.ComponentProps<'textarea'> & {
    /** Disables the field and says why in a tooltip. Takes the place of `disabled` while set. */
    disabledReason?: React.ReactNode
}

const InputGroupTextarea = React.forwardRef<React.ComponentRef<typeof Textarea>, InputGroupTextareaProps>(
    function InputGroupTextarea({ className, ...props }, ref) {
        return (
            <Textarea
                ref={ref}
                data-slot="input-group-control"
                className={cn('quill-input-group__control quill-input-group__control--textarea', className)}
                {...props}
            />
        )
    }
)

interface InputGroupNumberInputProps extends Omit<NumberField.Root.Props, 'className' | 'children'> {
    className?: string
    inputRef?: React.Ref<HTMLInputElement>
}

const InputGroupNumberInput = React.forwardRef<React.ComponentRef<typeof NumberField.Root>, InputGroupNumberInputProps>(
    function InputGroupNumberInput({ className, inputRef, ...rootProps }, ref) {
        return (
            <NumberField.Root ref={ref} {...rootProps}>
                <NumberField.ScrubArea data-slot="input-group-scrub-area" className="cursor-ew-resize">
                    <NumberField.Input
                        ref={inputRef}
                        data-slot="input-group-control"
                        className={cn(
                            'quill-input-group__control h-8 w-full min-w-0 px-2 py-0.5 text-[length:var(--text-ui,0.8125rem)] tabular-nums text-center outline-none placeholder:text-muted-foreground disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-50',
                            className
                        )}
                    />
                </NumberField.ScrubArea>
            </NumberField.Root>
        )
    }
)

export {
    InputGroup,
    InputGroupAddon,
    InputGroupButton,
    InputGroupText,
    InputGroupInput,
    InputGroupNumberInput,
    InputGroupTextarea,
}
