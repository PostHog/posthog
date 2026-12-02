import './TimeRangePicker.css'

import { useState } from 'react'

import { IconCalendar } from '@posthog/icons'
import { Button, DateTimePicker, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import {
    DEFAULT_TIME_RANGE_PRESETS,
    type TimeRangePreset,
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
    /** Drops the picked range, so the saved one applies again. Left out, the picker offers no reset. */
    onClear?: () => void
    defaultOpen?: boolean
    presets?: TimeRangePreset[]
    /** The project's timezone, which a saved time without an offset is in. Left out, it is the browser's. */
    timezone?: string
}

export function TimeRangePicker({
    value,
    onChange,
    onClear,
    defaultOpen = false,
    presets = DEFAULT_TIME_RANGE_PRESETS,
    timezone,
}: TimeRangePickerProps): JSX.Element {
    const [open, setOpen] = useState(defaultOpen)
    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger render={<Button size="sm" variant="outline" data-attr="dashboard-v2-time-range" />}>
                <IconCalendar />
                <span>{value ? describeTimeRange(value, presets, timezone) : 'No date range override'}</span>
            </PopoverTrigger>
            <PopoverContent align="start" className="TimeRangePicker__popover">
                <DateTimePicker
                    value={toPickerValue(value ?? { from: presets[0]?.from ?? 'now-7d', to: 'now' }, presets, timezone)}
                    ranges={pickerRanges(presets, timezone)}
                    onApply={(next) => {
                        onChange(fromPickerValue(next, presets))
                        setOpen(false)
                    }}
                    onCancel={() => setOpen(false)}
                />
                {onClear && (
                    <div className="TimeRangePicker__clear">
                        <Button
                            size="sm"
                            onClick={() => {
                                onClear()
                                setOpen(false)
                            }}
                            data-attr="dashboard-v2-time-range-reset"
                        >
                            Reset to saved range
                        </Button>
                    </div>
                )}
            </PopoverContent>
        </Popover>
    )
}
