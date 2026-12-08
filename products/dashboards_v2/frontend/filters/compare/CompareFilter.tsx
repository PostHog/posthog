import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { FilterActionMenuItems } from '../bar/FilterActionMenuItems'
import { FilterPillContent } from '../bar/FilterPillContent'
import type { FilterControlProps } from '../filterDefinition'
import { type CompareFilterConfig, type CompareTo, DEFAULT_COMPARE_OPTIONS, compareLabel } from './compareFilterSpec'

export function CompareFilter({
    filter,
    value,
    onChange,
    defaultOpen,
    actions,
}: FilterControlProps<CompareFilterConfig, CompareTo>): JSX.Element {
    const options = filter.config.options ?? DEFAULT_COMPARE_OPTIONS
    return (
        <DropdownMenu defaultOpen={defaultOpen}>
            <DropdownMenuTrigger
                render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filter-compare" />}
            >
                <FilterPillContent
                    label={filter.label ?? 'Compare'}
                    summary={value ? compareLabel(value, options) : undefined}
                />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
                <DropdownMenuRadioGroup
                    value={value ?? ''}
                    onValueChange={(next: string) => onChange(next ? (next as CompareTo) : undefined)}
                >
                    {/* A bar filter has no Remove action and Clear all skips it, so this is the only way back. */}
                    <DropdownMenuRadioItem value="">No comparison</DropdownMenuRadioItem>
                    {options.map((option) => (
                        <DropdownMenuRadioItem key={option.value} value={option.value}>
                            {option.label}
                        </DropdownMenuRadioItem>
                    ))}
                </DropdownMenuRadioGroup>
                <FilterActionMenuItems actions={actions} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
