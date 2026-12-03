import { useEffect, useState } from 'react'

import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { getOrdinalSuffix } from 'lib/utils/strings'

interface PercentileNumberInputProps {
    value: number | null | undefined
    onCommit: (value: number) => void
    /** Extra constraint on top of the 0 to 100 range, e.g. that a lower bound stays below the upper one. */
    isAllowed?: (value: number) => boolean
    disabled?: boolean
    'aria-label': string
    'data-attr': string
}

/** A percentile from 0 to 100, committed on blur or Enter so typing "99.9" doesn't run a query for every
 * keystroke. A value that isn't allowed is reverted to the last committed one. */
export function PercentileNumberInput({
    value,
    onCommit,
    isAllowed,
    disabled,
    'aria-label': ariaLabel,
    'data-attr': dataAttr,
}: PercentileNumberInputProps): JSX.Element {
    const [draft, setDraft] = useState<number | undefined>(value ?? undefined)

    useEffect(() => {
        setDraft(value ?? undefined)
    }, [value])

    const isValid = draft !== undefined && draft >= 0 && draft <= 100 && (!isAllowed || isAllowed(draft))

    const commit = (): void => {
        if (isValid && draft !== value) {
            onCommit(draft)
        } else if (!isValid) {
            setDraft(value ?? undefined)
        }
    }

    return (
        <LemonInput
            type="number"
            className="w-24 shrink-0"
            min={0}
            max={100}
            step={1}
            value={draft}
            onChange={setDraft}
            onBlur={commit}
            onPressEnter={commit}
            status={isValid ? 'default' : 'danger'}
            suffix={<span className="text-secondary">{draft !== undefined ? getOrdinalSuffix(draft) : 'th'}</span>}
            disabled={disabled}
            aria-label={ariaLabel}
            data-attr={dataAttr}
        />
    )
}
