import { createElement } from 'react'

import { type FilterControlProps, type FilterDefinition, defineFilter } from '../filterDefinition'
import { TIME_FILTER_SPEC, type TimeFilterConfig } from './timeFilterSpec'
import { TimeRangePicker } from './TimeRangePicker'
import type { TimeRangePreset } from './timeRanges'
import type { TimeRange } from './timeRangeSchema'

export type TimeFilterOptions = {
    presets?: TimeRangePreset[]
    /** The project's timezone, which a saved time without an offset is in. Left out, it is the browser's. */
    timezone?: string
}

export function createTimeFilter({ presets, timezone }: TimeFilterOptions = {}): FilterDefinition {
    const Control = ({
        filter,
        value,
        onChange,
        defaultOpen,
    }: FilterControlProps<TimeFilterConfig, TimeRange>): JSX.Element =>
        createElement(TimeRangePicker, {
            value: value ?? filter.config.default,
            onChange,
            onClear: value ? () => onChange(undefined) : undefined,
            presets,
            timezone,
            defaultOpen,
        })
    return defineFilter<TimeFilterConfig, TimeRange>({ ...TIME_FILTER_SPEC, Control })
}
