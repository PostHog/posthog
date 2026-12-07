import type { ReactElement } from 'react'

import { Badge, Text, Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@posthog/quill'

export interface PropertyFilter {
    key: string
    value: unknown
    operator?: string
    type?: string
    cohort_name?: string | null
    cohort_deleted?: boolean
    cohort_missing?: boolean
}

export interface PropertyFilterListProps {
    filters: PropertyFilter[]
}

function formatValue(value: unknown): string {
    if (Array.isArray(value)) {
        return value.join(', ')
    }
    return String(value ?? '')
}

interface OperatorDisplay {
    short: string
    full: string
}

const operatorDisplays: Record<string, OperatorDisplay> = {
    exact: { short: '=', full: 'exact match' },
    is_not: { short: '\u2260', full: 'does not equal' },
    icontains: { short: 'contains', full: 'contains (case insensitive)' },
    not_icontains: { short: 'not contains', full: 'does not contain' },
    starts_with: { short: 'starts with', full: 'starts with' },
    not_starts_with: { short: 'not starts with', full: 'does not start with' },
    ends_with: { short: 'ends with', full: 'ends with' },
    not_ends_with: { short: 'not ends with', full: 'does not end with' },
    regex: { short: '~', full: 'matches regex' },
    not_regex: { short: '!~', full: 'does not match regex' },
    gt: { short: '>', full: 'greater than' },
    gte: { short: '\u2265', full: 'greater than or equal' },
    lt: { short: '<', full: 'less than' },
    lte: { short: '\u2264', full: 'less than or equal' },
    is_set: { short: 'is set', full: 'property exists' },
    is_not_set: { short: 'is not set', full: 'property does not exist' },
    is_date_exact: { short: 'on', full: 'is on the date' },
    is_date_before: { short: 'before', full: 'is before the date' },
    is_date_after: { short: 'after', full: 'is after the date' },
    in: { short: 'in', full: 'is in' },
    not_in: { short: 'not in', full: 'is not in' },
    flag_evaluates_to: { short: '=', full: 'flag evaluates to' },
}

function cohortLabel(filter: PropertyFilter): string {
    const name = filter.cohort_name || `Cohort ${formatValue(filter.value)}`
    return filter.cohort_deleted || filter.cohort_missing ? `${name} (deleted)` : name
}

function filterLabel(filter: PropertyFilter): string {
    return filter.type === 'cohort' ? 'Cohort' : filter.key
}

function filterValue(filter: PropertyFilter): string {
    return filter.type === 'cohort' ? cohortLabel(filter) : formatValue(filter.value)
}

function getOperatorDisplay(operator?: string): OperatorDisplay {
    return operatorDisplays[operator ?? 'exact'] ?? { short: operator ?? '=', full: operator ?? 'equals' }
}

export function PropertyFilterList({ filters }: PropertyFilterListProps): ReactElement {
    if (filters.length === 0) {
        return (
            <Text size="sm" variant="muted" className="m-0">
                No property filters
            </Text>
        )
    }

    return (
        <TooltipProvider>
            <div className="flex flex-col gap-1.5">
                {filters.map((filter, i) => {
                    const op = getOperatorDisplay(filter.operator ?? (filter.type === 'cohort' ? 'in' : undefined))
                    return (
                        <div key={i} className="flex items-center gap-1.5 flex-wrap">
                            <Badge variant="info">{filterLabel(filter)}</Badge>
                            <Tooltip>
                                <TooltipTrigger
                                    render={
                                        <Text size="sm" variant="muted" render={<span />} className="cursor-default">
                                            {op.short}
                                        </Text>
                                    }
                                />
                                <TooltipContent side="top">{op.full}</TooltipContent>
                            </Tooltip>
                            {filter.operator !== 'is_set' && filter.operator !== 'is_not_set' && (
                                <Text size="sm" weight="medium" render={<span />}>
                                    {filterValue(filter)}
                                </Text>
                            )}
                        </div>
                    )
                })}
            </div>
        </TooltipProvider>
    )
}
