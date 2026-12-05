import { BuiltLogic, useValues } from 'kea'

import type { notebookNodeSQLV2LogicType } from '../notebookNodeSQLV2Logic'
import { NotebookCellMessage } from './NotebookCellMessage'

/** Shown while a code cell's saved results load, or when they can no longer be restored. */
export function NotebookCellRestoreMessage({
    dataLogic,
}: {
    dataLogic: BuiltLogic<notebookNodeSQLV2LogicType>
}): JSX.Element | null {
    const { resultRestoreUnavailable, isRestoringResult } = useValues(dataLogic)

    if (resultRestoreUnavailable) {
        return <NotebookCellMessage className="p-2">Run the cell again to see its full results.</NotebookCellMessage>
    }
    if (isRestoringResult) {
        return <NotebookCellMessage className="p-2">Loading saved results…</NotebookCellMessage>
    }
    return null
}
