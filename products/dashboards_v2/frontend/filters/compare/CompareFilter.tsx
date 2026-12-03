import { Toggle } from '@posthog/quill'

import type { FilterControlProps } from '../filterDefinition'
import type { CompareFilterConfig, CompareFilterValue } from './compareFilterSpec'

export function CompareFilter({
    value,
    onChange,
}: FilterControlProps<CompareFilterConfig, CompareFilterValue>): JSX.Element {
    return (
        <Toggle
            size="sm"
            variant="outline"
            pressed={value === 'previous'}
            onPressedChange={(pressed) => onChange(pressed ? 'previous' : undefined)}
            data-attr="dashboard-v2-compare-previous-period"
        >
            Compare to previous period
        </Toggle>
    )
}
