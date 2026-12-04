import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

export function New01Select<T extends string>({
    value,
    options,
    onChange,
    label,
    disabledReason,
    dataAttr,
}: {
    value: T | null
    options: { value: T; label: string }[]
    onChange: (value: T) => void
    label: string
    disabledReason?: string | null
    dataAttr: string
}): JSX.Element {
    return (
        <Select
            value={value}
            items={options}
            disabled={!!disabledReason}
            onValueChange={(next) => next !== null && onChange(next)}
        >
            <SelectTrigger aria-label={label} title={disabledReason ?? undefined} data-attr={dataAttr}>
                <SelectValue placeholder={label} />
            </SelectTrigger>
            <SelectContent>
                {options.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                        {option.label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
