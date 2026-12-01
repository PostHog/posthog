import { PercentileNumberInput } from './PercentileNumberInput'

export interface TrimmedMeanRange {
    math_trim_lower_percentile: number
    math_trim_upper_percentile: number
}

interface TrimmedMeanRangeInputProps {
    lower: number | null | undefined
    upper: number | null | undefined
    index: number
    onChange: (index: number, range: TrimmedMeanRange) => void
    disabled?: boolean
}

/** Lets a trimmed mean series pick the percentile range it keeps. Values outside the range are dropped before
 * averaging. */
export function TrimmedMeanRangeInput({
    lower,
    upper,
    index,
    onChange,
    disabled,
}: TrimmedMeanRangeInputProps): JSX.Element {
    return (
        <div className="flex items-center gap-1 shrink-0">
            <PercentileNumberInput
                value={lower}
                isAllowed={(value) => upper == null || value < upper}
                onCommit={(value) =>
                    upper != null &&
                    onChange(index, { math_trim_lower_percentile: value, math_trim_upper_percentile: upper })
                }
                disabled={disabled}
                aria-label="Lowest percentile kept"
                data-attr={`math-trim-lower-input-${index}`}
            />
            <span className="text-secondary">to</span>
            <PercentileNumberInput
                value={upper}
                isAllowed={(value) => lower == null || value > lower}
                onCommit={(value) =>
                    lower != null &&
                    onChange(index, { math_trim_lower_percentile: lower, math_trim_upper_percentile: value })
                }
                disabled={disabled}
                aria-label="Highest percentile kept"
                data-attr={`math-trim-upper-input-${index}`}
            />
        </div>
    )
}
