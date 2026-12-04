import { IconEllipsis } from '@posthog/icons'
import { LemonMenu, LemonMenuItems } from '@posthog/lemon-ui'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuTrigger,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { QuillMenuItems } from 'lib/ui/Menus/QuillMenuItems'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

/** The chart toggle and result menu under a SQL cell's output in Jupyter mode. */
export function NotebookSQLJupyterActions({
    showsChart,
    onToggleChart,
    items,
}: {
    showsChart: boolean
    /** Leave out when the cell has no result to chart. */
    onToggleChart?: () => void
    items: LemonMenuItems
}): JSX.Element {
    const quillSurface = useQuillSurface()
    const toggleLabel = showsChart ? 'Show table' : 'Show chart'

    if (quillSurface) {
        return (
            // The output area is set in the code font, which the controls would otherwise inherit.
            <span data-quill className="flex items-center gap-1 font-sans">
                {onToggleChart ? (
                    <Button size="xs" onClick={onToggleChart} data-attr="notebook-jupyter-sql-toggle-chart">
                        {toggleLabel}
                    </Button>
                ) : null}
                {items.length ? (
                    <DropdownMenu>
                        <Tooltip>
                            <TooltipTrigger
                                delay={0}
                                render={
                                    <DropdownMenuTrigger
                                        render={<Button size="icon-xs" aria-label="SQL result actions" />}
                                    />
                                }
                            >
                                <IconEllipsis />
                            </TooltipTrigger>
                            <TooltipContent>SQL result actions</TooltipContent>
                        </Tooltip>
                        <DropdownMenuContent align="end">
                            <QuillMenuItems items={items} />
                        </DropdownMenuContent>
                    </DropdownMenu>
                ) : null}
            </span>
        )
    }

    return (
        <>
            {onToggleChart ? (
                <LemonButton size="xsmall" onClick={onToggleChart} data-attr="notebook-jupyter-sql-toggle-chart">
                    {toggleLabel}
                </LemonButton>
            ) : null}
            {items.length ? (
                <LemonMenu items={items} placement="bottom-end">
                    <LemonButton size="xsmall" icon={<IconEllipsis />} aria-label="SQL result actions" />
                </LemonMenu>
            ) : null}
        </>
    )
}
