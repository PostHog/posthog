import { useId } from 'react'

import { Field, FieldDescription, FieldError, FieldLegend, FieldSet } from '@posthog/quill'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'

import type { AlertRecipientInputProps } from './AlertRecipientInput'

export function QuillAlertRecipientInput({
    addButton,
    label,
    help,
    error,
    extraInput,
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
                        <MemberSelectMultiple
                            idKey="id"
                            value={value}
                            onChange={(users) => onChange(users.map(({ id }) => id))}
                        />
                        {extraInput}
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
