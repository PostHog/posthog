import { Tooltip, TooltipContent, TooltipTrigger, cn } from '@posthog/quill'

// How much of the strong success color each heat step mixes over the card, lowest first, so the text on it keeps
// the theme's text color in light and dark mode. A mix in a style, because quill's scoped colors take no opacity modifier.
export const HEAT_SHARES = [5, 15, 25, 35, 50]

const CELL = 'block w-full rounded-sm px-2 py-1 text-center whitespace-nowrap tabular-nums'

/** One cell of a heatmap: a value shaded by its heat step, with its base in the tooltip. A null heat has no value.
 *  With `onClick` the cell is a button, so a person can open what is behind it. */
export const AiVisibilityHeatCell = ({
    heat,
    tooltip,
    onClick,
    'aria-label': ariaLabel,
    'data-attr': dataAttr,
    children,
}: {
    heat: number | null
    tooltip: React.ReactNode
    onClick?: () => void
    'aria-label'?: string
    'data-attr'?: string
    children: React.ReactNode
}): JSX.Element => {
    const style =
        heat === null
            ? undefined
            : { backgroundColor: `color-mix(in oklab, var(--success-foreground) ${HEAT_SHARES[heat]}%, transparent)` }
    const className = cn(
        CELL,
        heat === null && 'text-muted-foreground',
        onClick && 'cursor-pointer outline-offset-1 hover:ring-1 hover:ring-border focus-visible:outline-2'
    )
    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    onClick ? (
                        <button
                            type="button"
                            className={className}
                            style={style}
                            onClick={onClick}
                            aria-label={ariaLabel}
                            data-attr={dataAttr}
                        />
                    ) : (
                        <span className={className} style={style} aria-label={ariaLabel} />
                    )
                }
            >
                {children}
            </TooltipTrigger>
            <TooltipContent>{tooltip}</TooltipContent>
        </Tooltip>
    )
}
