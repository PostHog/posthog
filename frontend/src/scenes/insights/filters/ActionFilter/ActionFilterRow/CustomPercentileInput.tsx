import { useEffect, useState } from 'react'

import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { getOrdinalSuffix } from 'lib/utils/strings'

interface CustomPercentileInputProps {
    percentile: number | null | undefined
    index: number
    onChange: (index: number, percentile: number) => void
    disabled?: boolean
}

/** Lets a custom percentile series pick its percentile. The value is committed on blur or Enter, so typing
 * "99.9" doesn't run a query for every keystroke. */
export function CustomPercentileInput({
    percentile,
    index,
    onChange,
    disabled,
}: CustomPercentileInputProps): JSX.Element {
    const [draft, setDraft] = useState<number | undefined>(percentile ?? undefined)

    useEffect(() => {
        setDraft(percentile ?? undefined)
    }, [percentile])

    const isValid = draft !== undefined && draft >= 0 && draft <= 100

    const commit = (): void => {
        if (isValid && draft !== percentile) {
            onChange(index, draft)
        } else if (!isValid) {
            setDraft(percentile ?? undefined)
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
            aria-label="Percentile"
            data-attr={`math-percentile-input-${index}`}
        />
    )
}
