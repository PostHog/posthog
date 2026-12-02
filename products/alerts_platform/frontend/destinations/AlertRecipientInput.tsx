import { ReactNode, useId } from 'react'

import { AlertRecipientSelect, AlertRecipientSelection } from './AlertRecipientSelect'

export type AlertRecipientInputProps = {
    label: string
    help: string
    error?: string
    addButton: ReactNode
    value: AlertRecipientSelection
    onChange: (value: AlertRecipientSelection) => void
}

export function AlertRecipientInput({
    addButton,
    label,
    help,
    error,
    value,
    onChange,
}: AlertRecipientInputProps): JSX.Element {
    const descriptionId = useId()

    return (
        <fieldset className="@container space-y-1">
            <legend className="text-sm font-medium">{label}</legend>
            <div className="flex flex-col items-start gap-2 @xs:flex-row">
                <div className="flex w-full min-w-0 flex-1 flex-col gap-2">
                    <AlertRecipientSelect value={value} onChange={onChange} />
                </div>
                {addButton}
            </div>
            <p id={descriptionId} className={error ? 'm-0 text-xs text-danger' : 'm-0 text-xs text-muted-alt'}>
                {error ?? help}
            </p>
        </fieldset>
    )
}
