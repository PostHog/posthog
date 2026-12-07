import './PanelFilters.css'

/** Says how many of a panel's own filters aren't applied, from `usePanelFilters().rejectedOverrides`. */
export function IgnoredFiltersNote({ count, noun }: { count: number; noun: string }): JSX.Element | null {
    if (count === 0) {
        return null
    }
    return (
        <p
            className="PanelFilters__ignored"
            title="This dashboard has no filter of that kind, or the saved value doesn't fit it."
        >
            {count === 1
                ? `1 of this ${noun}'s filters isn't applied`
                : `${count} of this ${noun}'s filters aren't applied`}
        </p>
    )
}
