import { createContext } from 'react'

import type { NotebookVariable, NotebookVariableValue } from 'scenes/notebooks/Notebook/notebookVariables'

import type { NotebookAppBlockApi, NotebookAppInputKindEnumApi, WidgetFrameApi } from '../generated/api.schemas'

export interface CanvasInput extends NotebookVariable {
    label: string
    kind?: NotebookAppInputKindEnumApi
    options?: string[]
    min?: number
    max?: number
    step?: number
}

export interface NotebookCanvasSession {
    exports?: NotebookAppBlockApi['canvas_exports']
    inputs: CanvasInput[]
    frames: Record<string, string>
    pendingFrames?: string[]
    availableFrames?: string[]
    changeInput: (name: string, value: NotebookVariableValue) => void
    refreshState: { auto: boolean; busy: boolean; dirty: boolean; failed: boolean }
    apply: () => void
    setAuto: (value: boolean) => void
    setLegacyControls: (legacy: boolean) => void
}

export interface WidgetFrameSession {
    revision: string
    refreshVersionBindings?: () => void
    queryState?: { loading: boolean; error?: string }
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
