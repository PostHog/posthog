import { type ComponentProps, type FocusEvent } from 'react'

import { Input, Textarea } from '@posthog/quill'

type SaveOnBlurProps = {
    value: string | undefined
    /** Gets the trimmed text, and an empty string when the field was cleared. Not called when nothing changed. */
    onSave: (value: string) => void
}

// Keyed on the saved text, so an outside change such as an undo remounts the field with it.
function saveOnBlur({ value, onSave }: SaveOnBlurProps): {
    key: string
    defaultValue: string
    onBlur: (event: FocusEvent<HTMLInputElement | HTMLTextAreaElement>) => void
} {
    return {
        key: value ?? '',
        defaultValue: value ?? '',
        onBlur: (event) => {
            const text = event.target.value.trim()
            if (text !== (value ?? '')) {
                onSave(text)
            }
        },
    }
}

type Native<T> = Omit<T, 'value' | 'defaultValue' | 'onBlur'>

export function SaveOnBlurInput({
    value,
    onSave,
    ...props
}: SaveOnBlurProps & Native<ComponentProps<typeof Input>>): JSX.Element {
    const { key, ...field } = saveOnBlur({ value, onSave })
    return <Input key={key} {...props} {...field} />
}

export function SaveOnBlurTextarea({
    value,
    onSave,
    ...props
}: SaveOnBlurProps & Native<ComponentProps<typeof Textarea>>): JSX.Element {
    const { key, ...field } = saveOnBlur({ value, onSave })
    return <Textarea key={key} {...props} {...field} />
}
