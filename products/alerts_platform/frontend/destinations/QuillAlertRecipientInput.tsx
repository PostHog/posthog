import { useId } from 'react'

import { Field, FieldDescription, FieldError, FieldLegend, FieldSet } from '@posthog/quill'

import type { AlertRecipientInputProps } from './AlertRecipientInput'
import { AlertRecipientSelect } from './AlertRecipientSelect'

export function QuillAlertRecipientInput({
    addButton,
    label,
    help,
    error,
    value,
    onChange,
}: AlertRecipientInputProps): JSX.Element {
    const descriptionId = useId()

    return (
        <FieldSet className="@container gap-1">
            <FieldLegend variant="label">{label}</FieldLegend>
            <Field data-invalid={!!error}>
                <div className="flex flex-col items-start gap-2 @xs:flex-row">
                    <div className="flex w-full min-w-0 flex-1 flex-col gap-2">
                        <AlertRecipientSelect value={value} onChange={onChange} />
                    </div>
                    {addButton}
                </div>
                {error ? (
                    <FieldError id={descriptionId}>{error}</FieldError>
                ) : (
                    <FieldDescription id={descriptionId}>{help}</FieldDescription>
                )}
            </Field>
        </FieldSet>
    )
}
