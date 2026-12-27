import { AutocompleteItem, Button } from '@posthog/quill'

import { SlidingNumber } from './SlidingNumber'

/** A list option, so the arrow keys reach it from the search field like the rows, and Enter shows more. */
export function SidebarShowMoreRow({
    onClick,
    hiddenCount,
    loading = false,
    dataAttr,
}: {
    onClick: () => void
    hiddenCount?: number
    loading?: boolean
    dataAttr: string
}): JSX.Element {
    return (
        <AutocompleteItem
            value={`more:${dataAttr}`}
            onClick={onClick}
            data-attr={dataAttr}
            render={
                <Button
                    size="sm"
                    left
                    loading={loading}
                    className="w-full text-muted-foreground hover:text-foreground data-highlighted:border-transparent data-highlighted:bg-fill-hover data-highlighted:text-foreground data-highlighted:ring-0 [&>span]:w-full"
                />
            }
        >
            <span className="flex-1 text-left">Show more</span>
            {hiddenCount !== undefined && (
                <span className="shrink-0 text-xs font-normal tabular-nums text-muted-foreground">
                    <SlidingNumber value={hiddenCount} />
                </span>
            )}
        </AutocompleteItem>
    )
}
