import { createContext, type ReactNode } from 'react'

import type { NotebookAppLayoutApi, NotebookChartAppearanceApi } from '../generated/api.schemas'

export const NotebookChartAppearanceContext = createContext<{
    settings: NotebookChartAppearanceApi[]
    change?: (setting: NotebookChartAppearanceApi) => void
    editor?: ReactNode
} | null>(null)

export function parseChartAppearance(value: unknown, id: string): NotebookChartAppearanceApi {
    if (!value || typeof value !== 'object' || !/^[a-zA-Z0-9_-]{1,80}$/.test(id)) {
        throw new Error('Invalid chart appearance.')
    }
    const setting = value as NotebookChartAppearanceApi
    if (
        setting.id !== id ||
        (setting.title !== undefined &&
            (typeof setting.title !== 'string' || setting.title.length > 256 || setting.title.includes('\0'))) ||
        (setting.color !== undefined && !['blue', 'purple', 'green', 'orange', 'red'].includes(setting.color)) ||
        (setting.number_format !== undefined &&
            !['number', 'integer', 'compact', 'percent'].includes(setting.number_format)) ||
        (setting.show_legend !== undefined && typeof setting.show_legend !== 'boolean')
    ) {
        throw new Error('Invalid chart appearance.')
    }
    return {
        id,
        ...(setting.title !== undefined && { title: setting.title }),
        ...(setting.color !== undefined && { color: setting.color }),
        ...(setting.number_format !== undefined && { number_format: setting.number_format }),
        ...(setting.show_legend !== undefined && { show_legend: setting.show_legend }),
    }
}

export function resetAppearanceForNewCanvas(
    current: NotebookAppLayoutApi,
    next: NotebookAppLayoutApi
): NotebookAppLayoutApi {
    const canvasId = (layout: NotebookAppLayoutApi): string | undefined =>
        layout.blocks.find((block) => block.canvas_exports !== undefined)?.node_id
    return canvasId(current) === canvasId(next) ? next : { ...next, chart_settings: [] }
}
