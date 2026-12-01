import { DropdownMenu, DropdownMenuContent } from '@posthog/quill'

import type { MenuAction } from '../../menu/menuAction'
import { DROPDOWN_PARTS, MenuActionList } from '../../menu/MenuActionList'
import type { ChartClickTitle } from './chartClick'

export type OpenChartClick = { title: ChartClickTitle; actions: MenuAction[]; x: number; y: number }

/** The actions for a clicked item of a chart, in a menu at the point clicked. */
export function ChartClickMenu({ open, onClose }: { open: OpenChartClick | null; onClose: () => void }): JSX.Element {
    const point = open ? { x: open.x, y: open.y } : { x: 0, y: 0 }
    const anchor = { getBoundingClientRect: () => DOMRect.fromRect({ ...point, width: 0, height: 0 }) }
    return (
        <DropdownMenu open={!!open} onOpenChange={(next) => !next && onClose()}>
            <DropdownMenuContent anchor={anchor} align="start" className="min-w-48 max-w-80">
                {open && (
                    <>
                        <div className="flex items-baseline gap-3 px-2 pt-1.5 pb-2 border-b mb-1">
                            <div className="flex min-w-0 flex-col">
                                {open.title.property && (
                                    <span className="text-xs text-muted-foreground">{open.title.property}</span>
                                )}
                                <span className="truncate font-medium" title={open.title.value}>
                                    {open.title.value}
                                </span>
                            </div>
                            {open.title.count !== undefined && (
                                <span className="ml-auto text-xs tabular-nums text-muted-foreground">
                                    {open.title.count.toLocaleString()}
                                </span>
                            )}
                        </div>
                        <MenuActionList actions={open.actions} parts={DROPDOWN_PARTS} />
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
