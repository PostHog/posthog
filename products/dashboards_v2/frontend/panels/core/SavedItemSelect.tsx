import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

export type SavedItemOption = { value: string; label: string }

const NONE = '__none__'

/**
 * Picks one saved item a panel narrows to, such as a recordings collection or a tickets view. The host loads the
 * options, so the panel fetches nothing. An id the options don't hold, such as one deleted since, reads as unavailable.
 */
export function SavedItemSelect({
    label,
    noneLabel,
    unavailableLabel,
    value,
    options,
    onChange,
    dataAttr,
    loading,
}: {
    label: string
    noneLabel: string
    unavailableLabel: string
    value: string | undefined
    options: SavedItemOption[]
    /** Left out, the select is disabled. */
    onChange?: (value: string | undefined) => void
    dataAttr: string
    /** While true, a value the options don't hold yet reads as loading, not unavailable. */
    loading?: boolean
}): JSX.Element {
    const items = [{ value: NONE, label: noneLabel }, ...options]
    if (value && !options.some((option) => option.value === value)) {
        items.push({ value, label: loading ? 'Loading…' : unavailableLabel })
    }
    return (
        <Select
            items={items}
            value={value ?? NONE}
            onValueChange={(next) => onChange?.(next === NONE || next === null ? undefined : String(next))}
            disabled={!onChange}
        >
            <SelectTrigger size="sm" aria-label={label} data-attr={dataAttr} className="ph-no-capture ph-replay-block">
                <SelectValue />
            </SelectTrigger>
            <SelectContent className="ph-no-capture ph-replay-block">
                {items.map((item) => (
                    <SelectItem key={item.value} value={item.value}>
                        {item.label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
