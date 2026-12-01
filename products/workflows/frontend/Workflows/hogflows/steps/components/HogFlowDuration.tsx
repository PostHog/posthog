import { useEffect, useRef, useState } from 'react'

import { LemonInput, LemonSelect } from '@posthog/lemon-ui'

import { splitPartialDuration } from '../durations'

const MAX_VALUE_FOR_DURATION_UNIT: Record<string, number> = {
    d: 30,
    h: 24,
    m: 60,
    s: 60,
}

export const MAX_DELAY_VALUE_FOR_DURATION_UNIT: Record<string, number> = {
    d: 365,
    h: 24,
    m: 60,
    s: 60,
}

export const MAX_CONVERSION_WINDOW_FOR_DURATION_UNIT: Record<string, number> = {
    d: 365,
    h: 365 * 24,
    m: 365 * 24 * 60,
    s: 365 * 24 * 60 * 60,
}

const BLOCKED_NUMBER_INPUT_KEYS = new Set(['e', 'E', '+', '-'])

const MAX_FRACTION_DIGITS = 6
const EXPONENT_THRESHOLD = 1e21

export function HogFlowDuration({
    value,
    onChange,
    allowUnbounded = false,
    maxValueForUnit = MAX_VALUE_FOR_DURATION_UNIT,
}: {
    value: string
    onChange: (value: string) => void
    allowUnbounded?: boolean
    maxValueForUnit?: Record<string, number>
}): JSX.Element {
    const inputRef = useRef<HTMLInputElement>(null)
    const { amountText, unit } = splitPartialDuration(value)

    const parsedNumber = parseFloat(amountText)
    const numberValue = Number.isFinite(parsedNumber) ? parsedNumber : undefined

    const [displayNumber, setDisplayNumber] = useState(numberValue)
    useEffect(() => {
        setDisplayNumber(numberValue)
    }, [numberValue])

    const capToUnit = (n: number, u: string): number => (allowUnbounded ? n : Math.min(n, maxValueForUnit[u]))

    const clamp = (n: number): number => (n > 0 ? capToUnit(n, unit) : 1)

    const normalizeAmount = (n: number): number =>
        n >= EXPONENT_THRESHOLD ? maxValueForUnit[unit] : Number(n.toFixed(MAX_FRACTION_DIGITS))

    return (
        <div className="flex gap-2">
            <LemonInput
                type="number"
                inputRef={inputRef}
                value={displayNumber ?? NaN}
                min={0}
                max={allowUnbounded ? undefined : maxValueForUnit[unit]}
                step="any"
                onKeyDown={(e) => {
                    if (BLOCKED_NUMBER_INPUT_KEYS.has(e.key)) {
                        e.preventDefault()
                    }
                }}
                onChange={(v) => {
                    if (v == null || !Number.isFinite(v)) {
                        if (inputRef.current?.validity.badInput) {
                            return
                        }
                        setDisplayNumber(undefined)
                        onChange(`${unit}`)
                        return
                    }
                    const next = normalizeAmount(v)
                    setDisplayNumber(next)
                    onChange(`${next}${unit}`)
                }}
                onBlur={() => displayNumber !== undefined && onChange(`${clamp(displayNumber)}${unit}`)}
            />

            <LemonSelect
                options={[
                    { label: 'Second(s)', value: 's' },
                    { label: 'Minute(s)', value: 'm' },
                    { label: 'Hour(s)', value: 'h' },
                    { label: 'Day(s)', value: 'd' },
                ]}
                value={unit}
                onChange={(v) => onChange(`${displayNumber === undefined ? '' : capToUnit(displayNumber, v)}${v}`)}
            />
        </div>
    )
}
