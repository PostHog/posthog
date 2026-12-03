import { MathSettingsValues, isCustomPercentileMath, isTrimmedMeanMath } from 'lib/utils/mathSettings'

import { CustomPercentileInput } from './CustomPercentileInput'
import { TrimmedMeanRangeInput } from './TrimmedMeanRangeInput'

interface MathSettingsInputProps {
    math: string | null | undefined
    settings: MathSettingsValues
    index: number
    onChange: (index: number, settings: MathSettingsValues) => void
    disabled?: boolean
}

export function MathSettingsInput({
    math,
    settings,
    index,
    onChange,
    disabled,
}: MathSettingsInputProps): JSX.Element | null {
    if (isCustomPercentileMath(math)) {
        return (
            <CustomPercentileInput
                percentile={settings.math_percentile}
                index={index}
                onChange={(i, math_percentile) => onChange(i, { math_percentile })}
                disabled={disabled}
            />
        )
    }
    if (isTrimmedMeanMath(math)) {
        return (
            <TrimmedMeanRangeInput
                lower={settings.math_trim_lower_percentile}
                upper={settings.math_trim_upper_percentile}
                index={index}
                onChange={onChange}
                disabled={disabled}
            />
        )
    }
    return null
}
