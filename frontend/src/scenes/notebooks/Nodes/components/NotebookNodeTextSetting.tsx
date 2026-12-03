import { useId } from 'react'

import { LemonInput } from '@posthog/lemon-ui'
import { Field, FieldLabel, Input } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** A labelled text field in a node's settings panel. */
export function NotebookNodeTextSetting({
    label,
    value,
    onChange,
    placeholder,
}: {
    label: string
    value: string
    onChange: (value: string) => void
    placeholder?: string
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const id = useId()

    if (quillSurface) {
        return (
            <Field data-quill>
                <FieldLabel htmlFor={id}>{label}</FieldLabel>
                <Input
                    id={id}
                    size="sm"
                    value={value}
                    onChange={(event) => onChange(event.target.value)}
                    placeholder={placeholder}
                />
            </Field>
        )
    }

    return (
        <label className="flex flex-col gap-1">
            <span className="text-xs font-semibold text-secondary">{label}</span>
            <LemonInput value={value} onChange={onChange} placeholder={placeholder} />
        </label>
    )
}
