import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'

import { IconChip } from '@posthog/icons'

import { Popover } from 'lib/lemon-ui/Popover'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { humanFriendlyMilliseconds } from 'lib/utils/durations'
import { humanizeBytes } from 'lib/utils/numbers'

import { dataNodeLogic } from './dataNodeLogic'
import { formatCpuTime, getQueryExecutionStats } from './queryExecutionStats'

export function QueryExecutionDetails(): JSX.Element | null {
    const { queryLog, queryId, queryLogLoading, queryLogQueryId, elapsedTime, isShowingCachedResults } =
        useValues(dataNodeLogic)
    const { loadQueryLog } = useActions(dataNodeLogic)

    const [popoverVisible, setPopoverVisible] = useState(false)

    if (!queryId) {
        return null
    }

    const stats = getQueryExecutionStats(queryLog)
    const { memoryUsage = null, readBytes = null, cpuMicroseconds = null, queryDurationMs = null } = stats ?? {}
    const hasData = !!stats

    return (
        <Popover
            onClickOutside={() => setPopoverVisible(false)}
            onMouseEnterInside={() => setPopoverVisible(true)}
            onMouseLeaveInside={() => setPopoverVisible(false)}
            visible={popoverVisible}
            placement="bottom"
            showArrow={true}
            overlay={
                <div className="deprecated-space-y-1 p-2">
                    {queryLogLoading ? (
                        <div className="py-1">Loading execution details...</div>
                    ) : hasData ? (
                        <>
                            {memoryUsage !== null && (
                                <div className="flex justify-between items-start deprecated-space-x-2 py-1">
                                    <span>Memory usage:</span>
                                    <Tooltip title={`${memoryUsage} bytes`}>
                                        <span className="font-mono">{humanizeBytes(memoryUsage)}</span>
                                    </Tooltip>
                                </div>
                            )}
                            {readBytes !== null && (
                                <div className="flex justify-between items-start deprecated-space-x-2 py-1">
                                    <span>Data read:</span>
                                    <Tooltip title={`${readBytes} bytes`}>
                                        <span className="font-mono">{humanizeBytes(readBytes)}</span>
                                    </Tooltip>
                                </div>
                            )}
                            {cpuMicroseconds !== null && (
                                <div className="flex justify-between items-start deprecated-space-x-2 py-1">
                                    <span>CPU time:</span>
                                    <Tooltip title={`${cpuMicroseconds} microseconds`}>
                                        <span className="font-mono">{formatCpuTime(cpuMicroseconds)}</span>
                                    </Tooltip>
                                </div>
                            )}
                            {queryDurationMs !== null && (
                                <div className="flex justify-between items-start deprecated-space-x-2 py-1">
                                    <span>Database time:</span>
                                    {queryDurationMs > 999 ? (
                                        <Tooltip title={`${queryDurationMs}ms`}>
                                            <span className="font-mono">
                                                {humanFriendlyMilliseconds(queryDurationMs)}
                                            </span>
                                        </Tooltip>
                                    ) : (
                                        <span className="font-mono">{humanFriendlyMilliseconds(queryDurationMs)}</span>
                                    )}
                                </div>
                            )}
                            {elapsedTime && !isShowingCachedResults ? (
                                <div className="flex justify-between items-start deprecated-space-x-2 py-1">
                                    <Tooltip title="Time until results showed in your browser, including the transfer over your network">
                                        <span>Total time:</span>
                                    </Tooltip>
                                    <span className="font-mono">{humanFriendlyMilliseconds(elapsedTime)}</span>
                                </div>
                            ) : null}
                        </>
                    ) : (
                        <div className="py-1">No execution details available.</div>
                    )}
                </div>
            }
        >
            <div
                onClick={() => {
                    const newVisible = !popoverVisible
                    setPopoverVisible(newVisible)
                    if (newVisible) {
                        posthog.capture('query execution details viewed')
                    }
                }}
                onMouseEnter={() => {
                    if (!queryLogLoading && queryId && queryId !== queryLogQueryId) {
                        loadQueryLog(queryId)
                    }
                    if (!popoverVisible) {
                        setPopoverVisible(true)
                        posthog.capture('query execution details viewed')
                    }
                }}
                onMouseLeave={() => setPopoverVisible(false)}
                className="cursor-help text-xs flex items-center gap-1"
            >
                <IconChip />
                Execution details
            </div>
        </Popover>
    )
}
