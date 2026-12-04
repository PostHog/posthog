import { BuiltLogic, useActions, useValues } from 'kea'

import { useNotebookJupyterCommands } from 'lib/components/MarkdownNotebook/jupyterMode'

import { notebookCodeCellLogic } from 'products/notebooks/frontend/notebookCodeCellLogic'

import { notebookJupyterLogic } from '../Notebook/notebookJupyterLogic'
import type { notebookLogicType } from '../Notebook/notebookLogic'
import type { notebookNodeSQLV2LogicType } from './notebookNodeSQLV2Logic'

type CellValues = notebookNodeSQLV2LogicType['values']

export interface NotebookCodeCellRun extends Pick<
    CellValues,
    | 'isRunning'
    | 'runError'
    | 'isRestoringResult'
    | 'resultRestoreUnavailable'
    | 'page'
    | 'pageSize'
    | 'pageResult'
    | 'pageLoading'
    | 'operationBlockReason'
    | 'pendingKernelStart'
> {
    dataLogic: ReturnType<typeof notebookCodeCellLogic>
    runResult: CellValues['result']
    setPage: (page: number) => void
    setPageSize: (pageSize: number) => void
    isJupyterMode: boolean
    executionCount: number | null
}

/** The run state, paging and Jupyter execution count that the Python and SQL cells both read. */
export function useNotebookCodeCellRun(
    nodeId: string,
    notebookLogic: BuiltLogic<notebookLogicType>,
    attributes: Parameters<typeof notebookCodeCellLogic>[2],
    updateAttributes: Parameters<typeof notebookCodeCellLogic>[3]
): NotebookCodeCellRun {
    const dataLogic = notebookCodeCellLogic(nodeId, notebookLogic, attributes, updateAttributes)
    // Read each value by name: kea subscribes to what is read, so spreading would re-render on every change.
    const {
        isRunning,
        runError,
        isRestoringResult,
        resultRestoreUnavailable,
        page,
        pageSize,
        pageResult,
        pageLoading,
        operationBlockReason,
        pendingKernelStart,
        result: runResult,
    } = useValues(dataLogic)
    const { setPage, setPageSize } = useActions(dataLogic)
    const isJupyterMode = !!useNotebookJupyterCommands()
    const { executionCounts } = useValues(notebookJupyterLogic({ shortId: notebookLogic.props.shortId }))

    return {
        dataLogic,
        isRunning,
        runError,
        isRestoringResult,
        resultRestoreUnavailable,
        page,
        pageSize,
        pageResult,
        pageLoading,
        operationBlockReason,
        pendingKernelStart,
        runResult,
        setPage,
        setPageSize,
        isJupyterMode,
        executionCount: executionCounts[nodeId] ?? null,
    }
}
