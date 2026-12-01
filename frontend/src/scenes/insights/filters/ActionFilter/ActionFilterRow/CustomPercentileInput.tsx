import { PercentileNumberInput } from './PercentileNumberInput'

interface CustomPercentileInputProps {
    percentile: number | null | undefined
    index: number
    onChange: (index: number, percentile: number) => void
    disabled?: boolean
}

/** Lets a custom percentile series pick its percentile. */
export function CustomPercentileInput({
    percentile,
    index,
    onChange,
    disabled,
}: CustomPercentileInputProps): JSX.Element {
    return (
        <PercentileNumberInput
            value={percentile}
            onCommit={(value) => onChange(index, value)}
            disabled={disabled}
            aria-label="Percentile"
            data-attr={`math-percentile-input-${index}`}
        />
    )
}
