import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconChip } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Spinner, Text } from '@posthog/quill'

import { humanFriendlyMilliseconds } from 'lib/utils/durations'
import { humanizeBytes } from 'lib/utils/numbers'

import { dataNodeLogic } from './dataNodeLogic'
import { formatCpuTime, getQueryExecutionStats } from './queryExecutionStats'

export function QuillQueryExecutionDetails(): JSX.Element | null {
    const { queryLog, queryId, queryLogLoading, queryLogQueryId, elapsedTime, isShowingCachedResults } =
        useValues(dataNodeLogic)
    const { loadQueryLog } = useActions(dataNodeLogic)

    if (!queryId) {
        return null
    }

    const stats = getQueryExecutionStats(queryLog)
    const rows: { label: string; value: string }[] = []
    if (stats?.memoryUsage != null) {
        rows.push({ label: 'Memory usage', value: humanizeBytes(stats.memoryUsage) })
    }
    if (stats?.readBytes != null) {
        rows.push({ label: 'Data read', value: humanizeBytes(stats.readBytes) })
    }
    if (stats?.cpuMicroseconds != null) {
        rows.push({ label: 'CPU time', value: formatCpuTime(stats.cpuMicroseconds) })
    }
    if (stats?.queryDurationMs != null) {
        rows.push({ label: 'Database time', value: humanFriendlyMilliseconds(stats.queryDurationMs) ?? '' })
    }
    if (stats && elapsedTime && !isShowingCachedResults) {
        rows.push({ label: 'Total time', value: humanFriendlyMilliseconds(elapsedTime) ?? '' })
    }

    return (
        <Popover
            onOpenChange={(open) => {
                if (!open) {
                    return
                }
                if (!queryLogLoading && queryId !== queryLogQueryId) {
                    loadQueryLog(queryId)
                }
                posthog.capture('query execution details viewed')
            }}
        >
            <PopoverTrigger
                render={<Button size="sm" className="text-muted-foreground" data-attr="sql-editor-execution-details" />}
            >
                <IconChip />
                Execution details
            </PopoverTrigger>
            <PopoverContent side="top" align="end" className="w-64">
                {queryLogLoading ? (
                    <div className="flex items-center gap-2">
                        <Spinner />
                        <Text size="sm" className="m-0">
                            Loading execution details…
                        </Text>
                    </div>
                ) : rows.length > 0 ? (
                    <dl className="m-0 grid grid-cols-[1fr_auto] gap-x-4 gap-y-1.5 text-sm">
                        {rows.map(({ label, value }) => (
                            <div key={label} className="contents">
                                <dt className="text-muted-foreground">{label}</dt>
                                <dd className="m-0 text-end font-mono" translate="no">
                                    {value}
                                </dd>
                            </div>
                        ))}
                    </dl>
                ) : (
                    <Text size="sm" className="m-0 text-muted-foreground">
                        No execution details available.
                    </Text>
                )}
            </PopoverContent>
        </Popover>
    )
}
