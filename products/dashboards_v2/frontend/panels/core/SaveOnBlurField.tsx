import { type ComponentProps } from 'react'

import { Input, Textarea } from '@posthog/quill'

type Shared = {
    value: string | undefined
    /** Gets the trimmed text, and an empty string when the field was cleared. Not called when nothing changed. */
    onSave: (value: string) => void
}

/** A text field that saves when it loses focus, and shows an outside change such as an undo. */
export function SaveOnBlurField({
    value,
    onSave,
    multiline,
    ...props
}: Shared &
    (
        | ({ multiline?: false } & Omit<ComponentProps<typeof Input>, 'value' | 'defaultValue' | 'onBlur'>)
        | ({ multiline: true } & Omit<ComponentProps<typeof Textarea>, 'value' | 'defaultValue' | 'onBlur'>)
    )): JSX.Element {
    const save = (text: string): void => {
        if (text.trim() !== (value ?? '')) {
            onSave(text.trim())
        }
    }
    // Keyed on the saved text, so an outside change remounts the field with it.
    if (multiline) {
        return (
            <Textarea
                key={value ?? ''}
                {...(props as ComponentProps<typeof Textarea>)}
                defaultValue={value ?? ''}
                onBlur={(event) => save(event.target.value)}
            />
        )
    }
    return (
        <Input
            key={value ?? ''}
            {...(props as ComponentProps<typeof Input>)}
            defaultValue={value ?? ''}
            onBlur={(event) => save(event.target.value)}
        />
    )
}
