import { useValues } from 'kea'

import { objectsEqual } from 'lib/utils/objects'
import type { notebookLogic } from 'scenes/notebooks/Notebook/notebookLogic'
import {
    type NotebookVariable,
    getSavableNotebookVariables,
    parseNotebookVariables,
} from 'scenes/notebooks/Notebook/notebookVariables'

import { acceptsNotebookInputValue } from '../notebookInputValue'
import type { notebookNodeGeneratedWidgetLogic } from './notebookNodeGeneratedWidgetLogic'
import type { WidgetArtifactFrameProps } from './WidgetArtifactFrame'

type Notebook = ReturnType<typeof notebookLogic.build>
type Widget = ReturnType<typeof notebookNodeGeneratedWidgetLogic.build>

export function widgetControlNames(raw: unknown): string[] {
    return Array.isArray(raw) ? raw.filter((name): name is string => typeof name === 'string') : []
}

export function useWidgetControlVariables(notebook: Notebook, editable: boolean): NotebookVariable[] | null {
    const { variables, mode, isLocalOnly } = useValues(notebook)
    return editable && !isLocalOnly && mode === 'notebook' ? getSavableNotebookVariables(variables) : null
}

export function useLiveWidgetControls(
    notebook: Notebook,
    widget: Widget,
    allowed: unknown,
    editable: boolean
): Pick<WidgetArtifactFrameProps, 'inputs' | 'pendingFrames' | 'onStreamingChange' | 'onSetInput'> {
    const variables = useWidgetControlVariables(notebook, editable)
    const { pendingFrameNames } = useValues(widget)
    if (!variables) {
        return {}
    }
    const grantedNames = widgetControlNames(allowed)
    return {
        inputs: variables.filter((v) => grantedNames.includes(v.name)),
        pendingFrames: pendingFrameNames,
        onStreamingChange: widget.actions.streamFrame,
        async onSetInput(name, value) {
            const current = notebook.values.variables
            const input = current.find((v) => v.name === name)
            if (!input || !grantedNames.includes(name) || !acceptsNotebookInputValue(input.type, value)) {
                throw new Error('This widget cannot set that notebook variable to this value.')
            }
            const persisted = parseNotebookVariables(notebook.values.notebook?.variables).find((v) => v.name === name)
            if (persisted && objectsEqual(input.value, value) && objectsEqual(persisted.value, value)) {
                return
            }
            if (
                widget.values.notebookRunInProgress ||
                (widget.values.notebookIsBusy && !widget.values.isDataChainRunning)
            ) {
                throw new Error('Wait for the current notebook operation to finish.')
            }
            await notebook.asyncActions.setVariables(
                current.map((v) => (v === input ? { ...v, value } : v)),
                name
            )
            const saved = parseNotebookVariables(notebook.values.notebook?.variables).find((v) => v.name === name)
            if (!saved || !objectsEqual(saved.value, value)) {
                throw new Error('The notebook variable could not be saved. Try again.')
            }
        },
    }
}
