import { NotebookStaleReason } from '../../Notebook/notebookNodeStalenessLogic'
import { NotebookCellMessage } from './NotebookCellMessage'
import { NotebookRunDownstreamBanner } from './NotebookRunDownstreamBanner'
import { NotebookStaleCellBanner } from './NotebookStaleCellBanner'

export interface NotebookCellRunStatusProps {
    isStale: boolean
    staleReason: NotebookStaleReason | null
    staleDownstreamCount: number
    isChainRunning: boolean
    isRunning: boolean
    pendingKernelStart: boolean
    operationBlockReason: string | null
    onRunDownstream: () => void
}

export function NotebookCellRunStatus({
    isStale,
    staleReason,
    staleDownstreamCount,
    isChainRunning,
    isRunning,
    pendingKernelStart,
    operationBlockReason,
    onRunDownstream,
}: NotebookCellRunStatusProps): JSX.Element {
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
                        onRun={onRunDownstream}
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
