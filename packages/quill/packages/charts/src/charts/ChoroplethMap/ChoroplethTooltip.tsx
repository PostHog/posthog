import React from 'react'

import { TooltipSurface, TooltipSwatch } from '../../overlays/TooltipSurface'
import type { ChoroplethTooltipContext } from './types'

export interface ChoroplethTooltipProps<Meta> {
    ctx: ChoroplethTooltipContext<Meta>
    valueFormatter: (value: number) => string
}

function formatShare(fraction: number): string {
    return `${Math.round(fraction * 1000) / 10}%`
}

export function ChoroplethTooltip<Meta>({ ctx, valueFormatter }: ChoroplethTooltipProps<Meta>): React.ReactElement {
    const { area, total } = ctx
    const color = ctx.seriesData[0]?.color
    return (
        <TooltipSurface>
            <div className="flex items-center gap-2 mb-1">
                {color ? <TooltipSwatch color={color} /> : null}
                <span className="font-semibold">{area.name}</span>
            </div>
            {area.value === null ? (
                <div className="opacity-70">No data</div>
            ) : (
                <div className="flex items-center gap-2">
                    <strong>{valueFormatter(area.value)}</strong>
                    {total > 0 && area.value > 0 ? (
                        <span className="opacity-70">({formatShare(area.value / total)})</span>
                    ) : null}
                </div>
            )}
        </TooltipSurface>
    )
}
