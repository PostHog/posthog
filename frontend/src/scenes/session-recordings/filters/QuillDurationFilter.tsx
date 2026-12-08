import { useState } from 'react'

import { IconClock } from '@posthog/icons'
import {
    Button,
    NumberFieldGroup,
    NumberFieldInput,
    NumberFieldRoot,
    Popover,
    PopoverContent,
    PopoverTrigger,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectTriggerIcon,
    SelectValue,
} from '@posthog/quill'

import { convertSecondsToDuration } from 'lib/components/DurationPicker/DurationPicker'

import { DurationType, PropertyOperator, RecordingDurationFilter, SmallTimeUnit } from '~/types'

import { humanFriendlyDurationFilter } from './DurationFilter'

const SECONDS_PER_UNIT: Record<SmallTimeUnit, number> = { seconds: 1, minutes: 60, hours: 3600 }

const OPERATOR_LABELS: Record<string, string> = {
    [PropertyOperator.GreaterThan]: 'Longer than',
    [PropertyOperator.LessThan]: 'Shorter than',
}

const UNIT_LABELS: Record<SmallTimeUnit, string> = { seconds: 'seconds', minutes: 'minutes', hours: 'hours' }

const DURATION_TYPE_LABELS: Record<DurationType, string> = {
    duration: 'Total duration',
    active_seconds: 'Active duration',
    inactive_seconds: 'Inactive duration',
}

export function QuillDurationFilter({
    filter,
    onChange,
}: {
    filter: RecordingDurationFilter
    onChange: (filter: RecordingDurationFilter) => void
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const { timeValue, unit: initialUnit } = convertSecondsToDuration(filter.value || 0)
    // The unit is kept locally so typing 90 in minutes doesn't snap the field to hours.
    const [unit, setUnit] = useState<SmallTimeUnit>(initialUnit)
    const amount = Math.round(((filter.value || 0) / SECONDS_PER_UNIT[unit]) * 100) / 100

    return (
        <Popover
            open={open}
            onOpenChange={(next) => {
                setOpen(next)
                if (next) {
                    setUnit(convertSecondsToDuration(filter.value || 0).unit)
                }
            }}
        >
            <PopoverTrigger render={<Button variant="outline" data-attr="filters-duration-open" />}>
                <IconClock />
                <span className="text-nowrap">{humanFriendlyDurationFilter(filter, filter.key)}</span>
                <SelectTriggerIcon />
            </PopoverTrigger>
            <PopoverContent align="start" className="w-auto">
                <div className="flex flex-col gap-2">
                    <Select
                        value={filter.operator}
                        onValueChange={(operator) =>
                            operator && onChange({ ...filter, operator: operator as PropertyOperator })
                        }
                    >
                        <SelectTrigger aria-label="Comparison">
                            <SelectValue>{(value: string) => OPERATOR_LABELS[value]}</SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            {[PropertyOperator.GreaterThan, PropertyOperator.LessThan].map((operator) => (
                                <SelectItem key={operator} value={operator}>
                                    {OPERATOR_LABELS[operator]}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                    <div className="flex gap-2">
                        <NumberFieldRoot
                            className="w-24"
                            min={0}
                            value={timeValue === undefined ? null : amount}
                            onValueChange={(value: number | null) =>
                                onChange({ ...filter, value: Math.round((value ?? 0) * SECONDS_PER_UNIT[unit]) })
                            }
                            aria-label="Duration"
                        >
                            <NumberFieldGroup>
                                <NumberFieldInput data-attr="filters-duration-value" />
                            </NumberFieldGroup>
                        </NumberFieldRoot>
                        <Select
                            value={unit}
                            onValueChange={(next) => {
                                if (!next) {
                                    return
                                }
                                const nextUnit = next as SmallTimeUnit
                                setUnit(nextUnit)
                                onChange({ ...filter, value: Math.round(amount * SECONDS_PER_UNIT[nextUnit]) })
                            }}
                        >
                            <SelectTrigger aria-label="Unit" className="flex-1">
                                <SelectValue>{(value: SmallTimeUnit) => UNIT_LABELS[value]}</SelectValue>
                            </SelectTrigger>
                            <SelectContent>
                                {(Object.keys(UNIT_LABELS) as SmallTimeUnit[]).map((option) => (
                                    <SelectItem key={option} value={option}>
                                        {UNIT_LABELS[option]}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    <Select
                        value={filter.key}
                        onValueChange={(key) => key && onChange({ ...filter, key: key as DurationType })}
                    >
                        <SelectTrigger aria-label="Duration type">
                            <SelectValue>{(value: DurationType) => DURATION_TYPE_LABELS[value]}</SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            {(Object.keys(DURATION_TYPE_LABELS) as DurationType[]).map((key) => (
                                <SelectItem key={key} value={key}>
                                    {DURATION_TYPE_LABELS[key]}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                </div>
            </PopoverContent>
        </Popover>
    )
}
