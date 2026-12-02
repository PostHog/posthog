import { ReactNode, useId } from 'react'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'

export type AlertRecipientInputProps = {
    label: string
    help: string
    error?: string
    addButton: ReactNode
    extraInput?: ReactNode
    value: number[]
    onChange: (value: number[]) => void
}

export function AlertRecipientInput({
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
        <fieldset className="@container space-y-1">
            <legend className="text-sm font-medium">{label}</legend>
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
            <p id={descriptionId} className={error ? 'm-0 text-xs text-danger' : 'm-0 text-xs text-muted-alt'}>
                {error ?? help}
            </p>
        </fieldset>
    )
}
