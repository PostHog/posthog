import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import type { FilterOption } from './contentAutopilotFilterBarLogic'

// A quill Select reads a null value as nothing chosen, so the "All …" option, whose value is null, gets a key of its own.
// Every real value takes a prefix, so no topic name can collide with that key.
const ALL = 'all'
const VALUE_PREFIX = 'value:'
const toKey = (value: string | null): string => (value === null ? ALL : `${VALUE_PREFIX}${value}`)
const fromKey = (key: string): string | null => (key === ALL ? null : key.slice(VALUE_PREFIX.length))

/** One AI visibility filter as a select, with a null value for its "All …" option. */
export const AiVisibilityFilterSelect = <T extends string>({
    label,
    value,
    options,
    onChange,
    dataAttr,
}: {
    label: string
    value: T | null
    options: readonly (FilterOption & { value: T | null })[]
    onChange: (value: T | null) => void
    dataAttr: string
}): JSX.Element => (
    <Select<string> value={toKey(value)} onValueChange={(key) => key !== null && onChange(fromKey(key) as T | null)}>
        <SelectTrigger aria-label={label} data-attr={dataAttr}>
            <SelectValue>
                {(key: string | null) => options.find((option) => toKey(option.value) === key)?.label}
            </SelectValue>
        </SelectTrigger>
        <SelectContent>
            {options.map((option) => (
                <SelectItem key={toKey(option.value)} value={toKey(option.value)}>
                    {option.label}
                </SelectItem>
            ))}
        </SelectContent>
    </Select>
)
