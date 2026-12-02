import { createContext } from 'react'

import type { NotebookChartAppearanceApi } from '../generated/api.schemas'

export const NotebookChartAppearanceContext = createContext<{
    settings: NotebookChartAppearanceApi[]
    change?: (setting: NotebookChartAppearanceApi) => void
} | null>(null)

export function parseChartAppearance(value: unknown, id: string): NotebookChartAppearanceApi {
    if (!value || typeof value !== 'object' || !/^[a-zA-Z0-9_-]{1,80}$/.test(id)) {
        throw new Error('Invalid chart appearance.')
    }
    const setting = value as NotebookChartAppearanceApi
    if (
        setting.id !== id ||
        typeof setting.title !== 'string' ||
        setting.title.length > 256 ||
        !['blue', 'purple', 'green', 'orange', 'red'].includes(setting.color) ||
        !['number', 'integer', 'compact', 'percent'].includes(setting.number_format) ||
        typeof setting.show_legend !== 'boolean'
    ) {
        throw new Error('Invalid chart appearance.')
    }
    return {
        id,
        title: setting.title,
        color: setting.color,
        number_format: setting.number_format,
        show_legend: setting.show_legend,
    }
}
