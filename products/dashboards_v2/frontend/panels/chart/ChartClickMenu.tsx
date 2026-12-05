import './ChartClickMenu.css'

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
            <DropdownMenuContent anchor={anchor} align="start" className="ChartClickMenu__content">
                {open && (
                    <>
                        <div className="ChartClickMenu__title">
                            <div className="ChartClickMenu__heading">
                                {open.title.property && (
                                    <span className="ChartClickMenu__property">{open.title.property}</span>
                                )}
                                <span className="ChartClickMenu__value" title={open.title.value}>
                                    {open.title.value}
                                </span>
                            </div>
                            {open.title.count !== undefined && (
                                <span className="ChartClickMenu__count">{open.title.count.toLocaleString()}</span>
                            )}
                        </div>
                        <MenuActionList actions={open.actions} parts={DROPDOWN_PARTS} />
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
