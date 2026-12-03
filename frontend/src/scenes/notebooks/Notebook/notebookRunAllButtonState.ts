export interface NotebookRunAllButtonState {
    mode: 'run' | 'stop'
    loading: boolean
    disabledReason: string | undefined
    tooltip: string
}

export function getNotebookRunAllButtonState({
    isMarkdownNotebook,
    hasRunnableCells,
    isRunning,
    isStarting,
    isInterrupting,
    isShared,
    progressLabel,
}: {
    isMarkdownNotebook: boolean
    hasRunnableCells: boolean
    isRunning: boolean
    isStarting: boolean
    isInterrupting: boolean
    isShared: boolean
    progressLabel: string | null
}): NotebookRunAllButtonState | null {
    // Only a markdown notebook with something to run gets the button at all. Runnable means
    // SQL or Python, the same pair the backend plan walks — a notebook of Python cells alone
    // runs perfectly well, and reading the SQL summaries hid the button from it.
    if (!isMarkdownNotebook || !hasRunnableCells) {
        return null
    }
    if (isRunning) {
        return {
            mode: 'stop',
            loading: isInterrupting,
            disabledReason: isInterrupting ? 'Stopping the run' : undefined,
            tooltip: progressLabel ?? 'Stop the run',
        }
    }
    return {
        mode: 'run',
        loading: isStarting,
        disabledReason: isShared
            ? 'You can only run cells in the notebook itself'
            : isStarting
              ? 'Starting the run'
              : undefined,
        tooltip: 'Run every SQL and Python cell in order, stopping at the first one that fails',
    }
}
