import { useActions, useValues } from 'kea'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'

import { sqlEditorLogic } from './sqlEditorLogic'

export interface RunButtonHostProps {
    onRunQuery?: () => void
    runQueryLoading?: boolean
    runQueryDisabledReason?: string
    runQueryTooltip?: string
    onCancelQuery?: () => void
    cancelQueryLoading?: boolean
}

export interface RunButtonState {
    showCancel: boolean
    hasChangesToRun: boolean
    tooltip: string
    loading: boolean
    onClick: () => void
    runOptions: { runAtCursor: () => void; runInnermostSubquery: () => void } | null
}

export function useRunButtonState(
    { runQueryDisabledReason: _disabledReason, ...hostProps }: RunButtonHostProps,
    { allowRunOptions = true }: { allowRunOptions?: boolean } = {}
): RunButtonState {
    // Always called, so the hook order holds whichever button the props pick.
    const editorState = useEditorRunButtonState(allowRunOptions)
    return hostProps.onRunQuery ? hostRunButtonState({ ...hostProps, onRunQuery: hostProps.onRunQuery }) : editorState
}

function useEditorRunButtonState(allowRunOptions: boolean): RunButtonState {
    const { runQuery, runSubquery } = useActions(sqlEditorLogic)
    const { cancelQuery } = useActions(dataNodeLogic)
    const { responseLoading } = useValues(dataNodeLogic)
    const { isSourceQueryLastRun } = useValues(sqlEditorLogic)
    return editorRunButtonState({
        responseLoading,
        isSourceQueryLastRun,
        allowRunOptions,
        runQuery,
        runSubquery,
        cancelQuery,
    })
}

export function editorRunButtonState({
    responseLoading,
    isSourceQueryLastRun,
    allowRunOptions,
    runQuery,
    runSubquery,
    cancelQuery,
}: {
    responseLoading: boolean
    isSourceQueryLastRun: boolean
    allowRunOptions: boolean
    runQuery: () => void
    runSubquery: () => void
    cancelQuery: () => void
}): RunButtonState {
    // No index verdict colors this button. The per-filter report counts filters, and a count does
    // not track what a query costs: one selective filter bounds the read however many others scan,
    // and nothing here yet looks at the time range, which is what really decides how much is read.
    return {
        showCancel: responseLoading,
        hasChangesToRun: !isSourceQueryLastRun,
        tooltip: isSourceQueryLastRun ? 'No changes to run' : 'New changes to run',
        loading: false,
        onClick: () => (responseLoading ? cancelQuery() : runQuery()),
        runOptions:
            allowRunOptions && !responseLoading
                ? { runAtCursor: () => runQuery(), runInnermostSubquery: () => runSubquery() }
                : null,
    }
}

export function hostRunButtonState({
    onRunQuery,
    runQueryLoading,
    runQueryTooltip,
    onCancelQuery,
    cancelQueryLoading,
}: Omit<RunButtonHostProps, 'runQueryDisabledReason'> & { onRunQuery: () => void }): RunButtonState {
    const running = !!runQueryLoading
    const canCancel = running && !!onCancelQuery
    return {
        showCancel: canCancel,
        hasChangesToRun: true,
        tooltip: canCancel ? 'Stop the running query' : (runQueryTooltip ?? 'Run query'),
        loading: onCancelQuery ? !!cancelQueryLoading : running,
        onClick: () => {
            if (!running) {
                onRunQuery()
            } else if (onCancelQuery && !cancelQueryLoading) {
                // Guard against double submission: one cancel request at a time.
                onCancelQuery()
            }
        },
        runOptions: null,
    }
}
