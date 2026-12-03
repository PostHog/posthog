import { useActions, useValues } from 'kea'

import { IconPlay, IconStopFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { isMarkdownNotebookContent } from './markdownNotebookV2'
import { notebookLogic } from './notebookLogic'
import { getNotebookRunAllButtonState } from './notebookRunAllButtonState'
import { notebookRunLogic } from './notebookRunLogic'

export function QuillNotebookRunAllButton(): JSX.Element | null {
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

    if (!state) {
        return null
    }

    const stopping = state.mode === 'stop'
    return (
        <Button
            onClick={() => (stopping ? interruptRun() : startRun())}
            loading={state.loading}
            disabledReason={state.disabledReason}
            tooltip={state.tooltip}
            data-attr={stopping ? 'notebook-run-all-stop' : 'notebook-run-all'}
        >
            {stopping ? <IconStopFilled /> : <IconPlay />}
            {stopping ? 'Stop' : 'Run all'}
        </Button>
    )
}
