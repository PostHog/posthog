import { ReactNode, useId } from 'react'

import { LemonTextArea } from '@posthog/lemon-ui'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'

export type AlertRecipientInputProps = {
    label: string
    help: string
    error?: string
    addButton: ReactNode
} & (
    | { kind: 'email'; value: string; onChange: (value: string) => void }
    | { kind: 'in-app'; value: number[]; onChange: (value: number[]) => void }
)

export function AlertRecipientInput(props: AlertRecipientInputProps): JSX.Element {
    const descriptionId = useId()
    const { addButton, label, help, error } = props

    return (
        <fieldset className="@container space-y-1">
            <legend className="text-sm font-medium">{label}</legend>
            <div className="flex flex-col items-start gap-2 @xs:flex-row">
                <div className="w-full min-w-0 flex-1">
                    {props.kind === 'email' ? (
                        <LemonTextArea
                            aria-label={label}
                            aria-describedby={descriptionId}
                            aria-invalid={!!error}
                            minRows={2}
                            maxRows={5}
                            className="ph-no-capture ph-replay-block"
                            value={props.value}
                            onChange={props.onChange}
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
            <p id={descriptionId} className={error ? 'm-0 text-xs text-danger' : 'm-0 text-xs text-muted-alt'}>
                {error ?? help}
            </p>
        </fieldset>
    )
}
