import { useRef, useState } from 'react'

import { IconCalendar } from '@posthog/icons'
import { Button, DateTimePicker, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import {
    DEFAULT_QUICK_RANGES,
    type QuickRange,
    describeTimeRange,
    fromPickerValue,
    pickerRanges,
    toPickerValue,
} from './timeRanges'
import { type TimeRange } from './timeRangeSchema'

export type TimeRangePickerProps = {
    /** Left out, the picker shows that no range overrides the panels' own. */
    value?: TimeRange
    onChange: (time: TimeRange) => void
    reset?: { label: string; onReset: () => void }
    ranges?: QuickRange[]
    /** The project's timezone, which a saved time without an offset is in. Left out, it is the browser's. */
    timezone?: string
}

export function TimeRangePicker({
    value,
    onChange,
    reset,
    ranges = DEFAULT_QUICK_RANGES,
    timezone,
}: TimeRangePickerProps): JSX.Element {
    const [open, setOpen] = useState(false)
    const trigger = useRef<HTMLButtonElement>(null)
    return (
        <div className="flex flex-wrap items-center gap-1">
            <Popover open={open} onOpenChange={setOpen}>
                <PopoverTrigger
                    render={<Button ref={trigger} size="sm" variant="outline" data-attr="dashboard-v2-time-range" />}
                >
                    <IconCalendar />
                    <span>{value ? describeTimeRange(value, ranges, timezone) : 'No date range override'}</span>
                </PopoverTrigger>
                <PopoverContent align="start" className="w-auto p-0">
                    <DateTimePicker
                        value={toPickerValue(
                            value ?? { from: ranges[0]?.from ?? 'now-7d', to: 'now' },
                            ranges,
                            timezone
                        )}
                        ranges={pickerRanges(ranges, timezone)}
                        onApply={(next) => {
                            onChange(fromPickerValue(next, ranges))
                            setOpen(false)
                        }}
                        onCancel={() => setOpen(false)}
                    />
                </PopoverContent>
            </Popover>
            {reset && (
                <Button
                    size="sm"
                    variant="ghost"
                    data-attr="dashboard-v2-time-range-reset"
                    onClick={() => {
                        reset.onReset()
                        setOpen(false)
                        trigger.current?.focus()
                    }}
                >
                    {reset.label}
                </Button>
            )}
        </div>
    )
}
