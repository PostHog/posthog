import type { Series } from '@posthog/quill-charts'

import type { FilterControls } from '../../filters/filtersContext'
import { propertyClickAction } from '../../filters/property/propertyClickActions'
import type { MenuAction } from '../../menu/menuAction'
import type { ContentPanel } from '../core/panelSchema'
import type { ChartConfig } from './chartSpec'

export type ChartClick = {
    label: string
    value?: number
    /** The clicked series' frame labels, such as `breakdown` and `breakdown_value`. */
    labels?: Record<string, string>
}

/** A click on a series that stands for one category, whose frame labels ride on its `meta`. */
export function clickFromSeries(series: Series, value: number = series.data[0]): ChartClick {
    return { label: series.label, value, labels: series.meta as Record<string, string> | undefined }
}

export type ChartClickContext = { panel: ContentPanel<ChartConfig>; controls: FilterControls }

/** Something a click on a chart's item can do. A tile picks one to run on click, or `menu` to list them all. */
export type ChartClickAction = {
    /** Saved in a chart's `click`, so it must not change. */
    key: string
    label: string
    build: (click: ChartClick, context: ChartClickContext) => MenuAction | null
}

export const DEFAULT_CHART_CLICK_ACTIONS: ChartClickAction[] = [
    {
        key: 'filter-to',
        label: 'Filter to value',
        build: (click, { controls }) => propertyClickAction('filter-to', click.labels, controls),
    },
    {
        key: 'exclude',
        label: 'Exclude value',
        build: (click, { controls }) => propertyClickAction('exclude', click.labels, controls),
    },
]

export function withClickProperty(click: ChartClick, property: string | undefined): ChartClick {
    if (!property || click.labels?.breakdown) {
        return click
    }
    return { ...click, labels: { ...click.labels, breakdown: property, breakdown_value: click.label } }
}

export type ChartClickTitle = { property?: string; value: string; count?: number }

export function chartClickTitle(click: ChartClick): ChartClickTitle {
    const property = click.labels?.breakdown
    const words = property?.replace(/^\$/, '').replace(/[_-]+/g, ' ').trim()
    return {
        ...(words ? { property: `${words.charAt(0).toUpperCase()}${words.slice(1)}` } : {}),
        value: click.labels?.breakdown_value ?? click.label,
        ...(click.value !== undefined ? { count: click.value } : {}),
    }
}

export const CLICK_MENU = 'menu'
export const CLICK_NONE = 'none'

// An action that can't run, such as one waiting for a filter, opens in the menu so its reason shows.
export function resolveChartClick(
    click: string,
    actions: ChartClickAction[],
    event: ChartClick,
    context: ChartClickContext,
    showAll: boolean
): { run: MenuAction } | { menu: MenuAction[] } | null {
    const menu = showAll || click === CLICK_MENU
    const chosen = menu ? actions : actions.filter((action) => action.key === click)
    const entries = chosen.flatMap((action) => action.build(event, context) ?? [])
    if (entries.length === 0) {
        return null
    }
    if (!menu && !entries[0].disabledReason) {
        return { run: entries[0] }
    }
    return { menu: entries }
}
