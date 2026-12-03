import { useActions, useValues } from 'kea'

import { IconPlay, IconStopFilled } from '@posthog/icons'
import { LemonButton, LemonButtonProps } from '@posthog/lemon-ui'

import { isMarkdownNotebookContent } from './markdownNotebookV2'
import { notebookLogic } from './notebookLogic'
import { getNotebookRunAllButtonState } from './notebookRunAllButtonState'
import { notebookRunLogic } from './notebookRunLogic'

/** Runs every SQL and Python cell of the open notebook, in document order, or stops the run in progress. */
export const NotebookRunAllButton = (
    props: Pick<LemonButtonProps, 'children' | 'size' | 'type'>
): JSX.Element | null => {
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

    if (state.mode === 'stop') {
        return (
            <LemonButton
                {...props}
                onClick={() => interruptRun()}
                icon={<IconStopFilled />}
                loading={state.loading}
                disabledReason={state.disabledReason}
                tooltip={state.tooltip}
                data-attr="notebook-run-all-stop"
            >
                Stop
            </LemonButton>
        )
    }

    return (
        <LemonButton
            {...props}
            onClick={() => startRun()}
            icon={<IconPlay />}
            loading={state.loading}
            disabledReason={state.disabledReason}
            tooltip={state.tooltip}
            data-attr="notebook-run-all"
        >
            Run all
        </LemonButton>
    )
}
