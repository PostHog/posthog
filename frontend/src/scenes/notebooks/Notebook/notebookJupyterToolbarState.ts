import { useActions, useValues } from 'kea'

import { useNotebookJupyterCommands, useNotebookJupyterStoreValue } from 'lib/components/MarkdownNotebook/jupyterMode'

import { notebookJupyterLogic } from './notebookJupyterLogic'
import { notebookKernelInfoLogic } from './notebookKernelInfoLogic'
import { notebookLogic } from './notebookLogic'
import { notebookRunLogic } from './notebookRunLogic'
import { notebookSettingsLogic } from './notebookSettingsLogic'

const NO_CELL_REASON = 'Select a cell first'

export type NotebookJupyterCellType = 'code' | 'markdown'

export const NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS: { value: NotebookJupyterCellType; label: string }[] = [
    { value: 'code', label: 'Code' },
    { value: 'markdown', label: 'Markdown' },
]

type JupyterCommands = NonNullable<ReturnType<typeof useNotebookJupyterCommands>>

export type NotebookJupyterToolbarState = {
    jupyter: JupyterCommands
    activeCellId: string | null
    activeCellKind: ReturnType<JupyterCommands['getCellKind']>
    activeCellType: NotebookJupyterCellType | null
    isBusy: boolean
    kernelStatus: string
    showKernelInfo: boolean
    runCellDisabledReason: string | undefined
    interruptDisabledReason: string | undefined
    restartDisabledReason: string | undefined
    restartAndRunAllDisabledReason: string | undefined
    moveDisabledReason: string | undefined
    cellTypeDisabledReason: string | undefined
    runCell: () => void
    interrupt: () => void
    restart: () => void
    restartAndRunAll: () => void
    insertCellBelow: () => void
    moveUp: () => void
    moveDown: () => void
    setCellType: (value: NotebookJupyterCellType | null) => void
    openShortcuts: () => void
    toggleKernelInfo: () => void
}

export type NotebookJupyterToolbarViewProps = {
    state: NotebookJupyterToolbarState
    isExpanded: boolean
    onToggleExpanded: () => void
    /** Whether the collapsed bar renders in the scene toolbar's container rather than above the cells. */
    hasCollapsedContainer: boolean
}

function getKernelStatus(isRestarting: boolean, isBusy: boolean, statusLabel: string | undefined): string {
    if (isRestarting) {
        return 'Restarting'
    }
    if (isBusy) {
        return 'Busy'
    }
    return !statusLabel || statusLabel === 'Running' ? 'Idle' : statusLabel
}

function getRunCellDisabledReason(
    activeCellKind: ReturnType<JupyterCommands['getCellKind']>,
    runHandlerDisabledReason: string | null | undefined
): string | undefined {
    if (!activeCellKind) {
        return NO_CELL_REASON
    }
    return activeCellKind === 'code' ? runHandlerDisabledReason || undefined : undefined
}

/** Everything the Jupyter toolbar shows and does, shared by the LemonUI and quill toolbars. Null outside Jupyter mode. */
export function useNotebookJupyterToolbarState(): NotebookJupyterToolbarState | null {
    const jupyter = useNotebookJupyterCommands()
    const { shortId, isShared } = useValues(notebookLogic)
    const { statusInfo, isStarting } = useValues(notebookKernelInfoLogic({ shortId, isShared }))
    const { isRunning: isRunAllRunning } = useValues(notebookRunLogic({ shortId }))
    const { interruptRun: interruptRunAll } = useActions(notebookRunLogic({ shortId }))
    const { isRestartingKernel } = useValues(notebookJupyterLogic({ shortId }))
    const { requestKernelRestart } = useActions(notebookJupyterLogic({ shortId }))
    const { showKernelInfo } = useValues(notebookSettingsLogic)
    const { setShowKernelInfo } = useActions(notebookSettingsLogic)
    const activeCellId = useNotebookJupyterStoreValue((state) => state.activeCellId)
    const activeRunHandler = useNotebookJupyterStoreValue((state) =>
        state.activeCellId ? (state.runHandlers.get(state.activeCellId) ?? null) : null
    )
    const runningHandler = useNotebookJupyterStoreValue(
        (state) => [...state.runHandlers.values()].find((handler) => handler.isRunning && !handler.isQueued) ?? null
    )

    if (!jupyter) {
        return null
    }

    const activeCellKind = jupyter.getCellKind(activeCellId)
    const isBusy = !!runningHandler || isRunAllRunning || isRestartingKernel || isStarting
    const kernelStatus = getKernelStatus(isRestartingKernel, isBusy, statusInfo?.label)
    const activeCellType = activeCellKind === 'code' || activeCellKind === 'markdown' ? activeCellKind : null
    const restartingReason = isRestartingKernel ? 'The kernel is restarting' : undefined

    return {
        jupyter,
        activeCellId,
        activeCellKind,
        activeCellType,
        isBusy,
        kernelStatus,
        showKernelInfo,
        runCellDisabledReason: getRunCellDisabledReason(activeCellKind, activeRunHandler?.disabledReason),
        interruptDisabledReason: runningHandler || isRunAllRunning ? undefined : 'Nothing is running',
        restartDisabledReason: restartingReason,
        restartAndRunAllDisabledReason:
            restartingReason ?? (isRunAllRunning ? 'All cells are already running' : undefined),
        moveDisabledReason: activeCellKind ? undefined : NO_CELL_REASON,
        cellTypeDisabledReason: activeCellType ? undefined : 'Select a code or markdown cell to change its type',
        runCell: () => jupyter.executeCommand('run-and-advance', activeCellId),
        interrupt: () => {
            if (isRunAllRunning) {
                interruptRunAll()
                return
            }
            const handler =
                activeRunHandler?.isRunning && !activeRunHandler.isQueued ? activeRunHandler : runningHandler
            handler?.interrupt?.()
        },
        restart: () => requestKernelRestart(),
        restartAndRunAll: () => requestKernelRestart(true),
        insertCellBelow: () => jupyter.insertCell(activeCellId, 'below', { edit: true }),
        moveUp: () => jupyter.executeCommand('move-up', activeCellId),
        moveDown: () => jupyter.executeCommand('move-down', activeCellId),
        setCellType: (value) => {
            if (value && value !== activeCellKind) {
                jupyter.executeCommand(value === 'markdown' ? 'to-markdown' : 'to-code', activeCellId)
            }
        },
        openShortcuts: () => jupyter.store.setShortcutsOpen(true),
        toggleKernelInfo: () => setShowKernelInfo(!showKernelInfo),
    }
}
