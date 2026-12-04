import type React from 'react'

import type { DensityColorScale } from '../../core/density-ramp'
import type { ChartTheme, TooltipContext } from '../../core/types'

/** `countries` keys areas by ISO 3166-1 alpha-2 code (`US`), `regions` by ISO 3166-2 (`US-CA`). */
export type ChoroplethGeography = 'countries' | 'regions'

export interface ChoroplethDatum<Meta = unknown> {
    /** Unknown codes are ignored. */
    id: string
    value: number
    /** Name shown in the tooltip. Defaults to the map's name for the area. */
    label?: string
    meta?: Meta
}

export interface ChoroplethAreaDatum<Meta = unknown> {
    id: string
    name: string
    /** `null` when `data` has no entry for the area. */
    value: number | null
    meta?: Meta
}

/** `TooltipContext` plus the hovered area and the total of all values. */
export type ChoroplethTooltipContext<Meta = unknown> = TooltipContext<Meta> & {
    area: ChoroplethAreaDatum<Meta>
    total: number
}

export interface ChoroplethMapConfig {
    /** How values map to fill intensity. Defaults to `auto`, which picks `log` or `linear` from the data. */
    colorScale?: DensityColorScale
    /** Accent the fill ramps from (hex, rgb, or `var(--…)`). Defaults to the first theme palette color. */
    color?: string
    /** Formats values in the default tooltip. Defaults to `toLocaleString`. */
    valueFormatter?: (value: number) => string
    tooltip?: {
        /** Show the tooltip on hover. Defaults to true. */
        enabled?: boolean
    }
}

export interface ChoroplethMapProps<Meta = unknown> {
    geography: ChoroplethGeography
    data: ChoroplethDatum<Meta>[]
    /** Defaults to the nearest `ChartThemeProvider`, then the quill CSS vars. */
    theme?: ChartTheme
    config?: ChoroplethMapConfig
    tooltip?: (ctx: ChoroplethTooltipContext<Meta>) => React.ReactNode
    /** Fires for any area with a code, including one with no value. */
    onAreaClick?: (area: ChoroplethAreaDatum<Meta>) => void
    className?: string
    dataAttr?: string
    children?: React.ReactNode
    onError?: (error: Error, info: React.ErrorInfo) => void
}
