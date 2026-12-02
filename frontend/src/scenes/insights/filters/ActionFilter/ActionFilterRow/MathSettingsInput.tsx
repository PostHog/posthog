import { MathSettingsValues, isCustomPercentileMath } from 'lib/utils/mathSettings'

import { CustomPercentileInput } from './CustomPercentileInput'

interface MathSettingsInputProps {
    math: string | null | undefined
    settings: MathSettingsValues
    index: number
    onChange: (index: number, settings: MathSettingsValues) => void
    disabled?: boolean
}

/** The input for math types that need settings beyond the math type itself, such as a custom percentile's value. */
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
    return null
}
