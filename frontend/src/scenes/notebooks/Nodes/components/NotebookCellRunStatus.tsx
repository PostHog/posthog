import { BuiltLogic, useActions, useValues } from 'kea'

import type { notebookLogicType } from '../../Notebook/notebookLogic'
import type { notebookNodeSQLV2LogicType } from '../notebookNodeSQLV2Logic'
import { NotebookCellMessage } from './NotebookCellMessage'
import { NotebookRunDownstreamBanner } from './NotebookRunDownstreamBanner'
import { NotebookStaleCellBanner } from './NotebookStaleCellBanner'

export interface NotebookCellRunStatusProps {
    nodeId: string
    notebookLogic: BuiltLogic<notebookLogicType>
    dataLogic: BuiltLogic<notebookNodeSQLV2LogicType>
}

/** The stale and run-downstream banners, plus the sandbox start message, above a code cell's output. */
export function NotebookCellRunStatus({ nodeId, notebookLogic, dataLogic }: NotebookCellRunStatusProps): JSX.Element {
    const {
        isStale,
        staleReason,
        staleDownstreamCount,
        isChainRunning,
        isRunning,
        pendingKernelStart,
        operationBlockReason,
    } = useValues(dataLogic)
    const { runStaleChain } = useActions(dataLogic)

    return (
        <>
            {isStale ? (
                <div className="shrink-0 pb-2" onClick={(event) => event.stopPropagation()}>
                    <NotebookStaleCellBanner reason={staleReason ?? undefined} />
                </div>
            ) : staleDownstreamCount > 0 && !isChainRunning ? (
                <div className="shrink-0 pb-2" onClick={(event) => event.stopPropagation()}>
                    <NotebookRunDownstreamBanner
                        count={staleDownstreamCount}
                        onRun={() => runStaleChain(notebookLogic.values.content ?? null, nodeId)}
                        disabledReason={isRunning ? 'This cell is running' : (operationBlockReason ?? undefined)}
                    />
                </div>
            ) : null}
            {isRunning && pendingKernelStart ? (
                <NotebookCellMessage className="shrink-0 px-2 pt-1 pb-2">Starting compute sandbox…</NotebookCellMessage>
            ) : null}
        </>
    )
}
