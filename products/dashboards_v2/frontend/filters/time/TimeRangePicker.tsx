import './TimeRangePicker.css'

import { useState } from 'react'

import { IconCalendar, IconX } from '@posthog/icons'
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
    defaultOpen?: boolean
    presets?: TimeRangePreset[]
    /** The project's timezone, which a saved time without an offset is in. Left out, it is the browser's. */
    timezone?: string
    /** What the button says with no range picked. */
    emptyLabel?: string
    /** Given, a button next to the picker clears a picked range. */
    onClear?: () => void
    /** Shows the range without letting it change, for someone who can't edit. */
    disabled?: boolean
}

export function TimeRangePicker({
    value,
    onChange,
    defaultOpen = false,
    presets = DEFAULT_TIME_RANGE_PRESETS,
    timezone,
    emptyLabel = 'No date range override',
    onClear,
    disabled = false,
}: TimeRangePickerProps): JSX.Element {
    const [open, setOpen] = useState(defaultOpen)
    const picker = (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger
                render={<Button size="sm" variant="outline" disabled={disabled} data-attr="dashboard-v2-time-range" />}
            >
                <IconCalendar />
                <span>{value ? describeTimeRange(value, presets, timezone) : emptyLabel}</span>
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
            </PopoverContent>
        </Popover>
    )
    if (!onClear || !value || disabled) {
        return picker
    }
    return (
        <span className="TimeRangePicker__cleared">
            {picker}
            <Button
                size="icon-sm"
                aria-label="Clear date range"
                onClick={onClear}
                data-attr="dashboard-v2-time-range-clear"
            >
                <IconX />
            </Button>
        </span>
    )
}
