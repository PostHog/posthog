import { useActions, useValues } from 'kea'

import { isMarkdownNotebookContent } from './markdownNotebookV2'
import { notebookLogic } from './notebookLogic'
import { NotebookRunAllButtonState, getNotebookRunAllButtonState } from './notebookRunAllButtonState'
import { notebookRunLogic } from './notebookRunLogic'

export function useNotebookRunAll(): {
    state: NotebookRunAllButtonState | null
    startRun: () => void
    interruptRun: () => void
} {
    const { content, shortId, isShared, runnableCellNodeIds } = useValues(notebookLogic)
    const { isRunning, isStarting, isInterrupting, progressLabel } = useValues(notebookRunLogic({ shortId }))
    const { startRun, interruptRun } = useActions(notebookRunLogic({ shortId }))

    const state = getNotebookRunAllButtonState({
        isMarkdownNotebook: isMarkdownNotebookContent(content),
        hasRunnableCells: runnableCellNodeIds.length > 0,
        isRunning,
        isStarting,
        isInterrupting,
        isShared,
        progressLabel,
    })
    return { state, startRun, interruptRun }
}
