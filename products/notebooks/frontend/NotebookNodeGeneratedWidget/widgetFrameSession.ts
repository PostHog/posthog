import { createContext } from 'react'

import type { NotebookVariable, NotebookVariableValue } from 'scenes/notebooks/Notebook/notebookVariables'

import type {
    NotebookAppBlockApi,
    NotebookAppInputKindEnumApi,
    NotebookChartAppearanceApi,
    WidgetFrameApi,
} from '../generated/api.schemas'

export interface CanvasInput extends NotebookVariable {
    label: string
    kind?: NotebookAppInputKindEnumApi
    options?: string[]
    min?: number
    max?: number
    step?: number
}

export interface NotebookCanvasSession {
    chartSettings?: NotebookChartAppearanceApi[]
    changeChart?: (setting: NotebookChartAppearanceApi) => void
    exports?: NotebookAppBlockApi['canvas_exports']
    inputs: CanvasInput[]
    frames: Record<string, string>
    changeInput: (name: string, value: NotebookVariableValue) => void
    refreshState: { auto: boolean; busy: boolean; dirty: boolean; failed: boolean }
    apply: () => void
    setAuto: (value: boolean) => void
    setLegacyControls: (legacy: boolean) => void
}

export interface WidgetFrameSession {
    revision: string
    refreshVersionBindings?: () => void
    canvas?: NotebookCanvasSession
    read: (
        slot: string,
        offset: number,
        limit: number,
        load: (offset: number, limit: number, runId?: string) => Promise<WidgetFrameApi>
    ) => Promise<WidgetFrameApi>
}

export const WidgetFrameSessionContext = createContext<
    (nodeId: string, versionId: string | null) => WidgetFrameSession
>(() => ({ revision: '', read: (_slot, offset, limit, load) => load(offset, limit) }))
