import { useId } from 'react'

import { Field, FieldDescription, FieldError, FieldLegend, FieldSet, Textarea } from '@posthog/quill'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'

import type { AlertRecipientInputProps } from './AlertRecipientInput'

export function QuillAlertRecipientInput(props: AlertRecipientInputProps): JSX.Element {
    const descriptionId = useId()
    const { addButton, label, help, error } = props

    return (
        <FieldSet className="@container gap-1">
            <FieldLegend variant="label">{label}</FieldLegend>
            <Field data-invalid={!!error}>
                <div className="flex flex-col items-start gap-2 @xs:flex-row">
                    <div className="w-full min-w-0 flex-1">
                        {props.kind === 'email' ? (
                            <Textarea
                                aria-label={label}
                                aria-describedby={descriptionId}
                                aria-invalid={!!error}
                                rows={2}
                                className="ph-no-capture ph-replay-block"
                                value={props.value}
                                onChange={(event) => props.onChange(event.currentTarget.value)}
                            />
                        ) : (
                            <MemberSelectMultiple
                                idKey="id"
                                value={props.value}
                                onChange={(users) => props.onChange(users.map(({ id }) => id))}
                            />
                        )}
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
