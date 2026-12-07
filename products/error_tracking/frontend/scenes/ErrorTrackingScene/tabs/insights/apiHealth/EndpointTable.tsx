import { useState } from 'react'

import { type ChartTheme, Sparkline } from '@posthog/quill-charts'

import {
    Badge,
    Button,
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableEmpty,
    TableHead,
    TableHeader,
    TableRow,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from 'lib/ui/quill'
import { humanFriendlyLargeNumber } from 'lib/utils/numbers'

import { BandFilter } from '../releaseBreakdown'
import { Endpoint } from './apiHealth'

const COLUMN_COUNT = 7
const COLLAPSED_ROWS = 10
const SPARKLINE_HEIGHT = 24

function EndpointButton({
    endpoint,
    onSelectEndpoint,
}: {
    endpoint: Endpoint
    onSelectEndpoint: (filters: BandFilter[]) => void
}): JSX.Element {
    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <Button
                        variant="default"
                        size="sm"
                        className="h-6 w-full min-w-0 justify-start gap-1.5 px-1.5 text-xs"
                        data-attr="error-tracking-insights-endpoint-filter"
                        onClick={() => onSelectEndpoint(endpoint.filters)}
                    />
                }
            >
                {endpoint.method ? <span className="shrink-0 font-semibold">{endpoint.method}</span> : null}
                <span className="truncate font-mono">{endpoint.route}</span>
            </TooltipTrigger>
            <TooltipContent>Filter this tab down to this endpoint</TooltipContent>
        </Tooltip>
    )
}

function ChangeCell({ endpoint }: { endpoint: Endpoint }): JSX.Element {
    if (endpoint.changePct === null) {
        return (
            <Tooltip>
                <TooltipTrigger render={<Badge variant="warning" />}>New</TooltipTrigger>
                <TooltipContent>No exceptions on this endpoint in the previous period</TooltipContent>
            </Tooltip>
        )
    }
    const rounded = Math.round(endpoint.changePct)
    if (rounded === 0) {
        return <span className="text-secondary">0%</span>
    }
    return (
        <span className={rounded > 0 ? 'text-destructive-foreground' : 'text-success-foreground'}>
            {rounded > 0 ? '+' : ''}
            {rounded}%
        </span>
    )
}

function EndpointRows({
    endpoints,
    loading,
    theme,
    incompleteTail,
    onSelectEndpoint,
}: {
    endpoints: Endpoint[]
    loading: boolean
    theme: ChartTheme
    incompleteTail: boolean
    onSelectEndpoint: (filters: BandFilter[]) => void
}): JSX.Element {
    if (loading) {
        return (
            <TableBody>
                <TableRow>
                    <TableCell colSpan={COLUMN_COUNT}>
                        <div className="space-y-2 py-1">
                            {Array.from({ length: 6 }).map((_, index) => (
                                <Skeleton key={index} className="h-3.5 w-full" />
                            ))}
                        </div>
                    </TableCell>
                </TableRow>
            </TableBody>
        )
    }
    if (endpoints.length === 0) {
        return <TableEmpty className="py-6 text-secondary">No endpoint exceptions in this period.</TableEmpty>
    }
    return (
        <TableBody>
            {endpoints.map((endpoint) => (
                <TableRow key={endpoint.key}>
                    <TableCell expand className="max-w-0 min-w-64">
                        <EndpointButton endpoint={endpoint} onSelectEndpoint={onSelectEndpoint} />
                    </TableCell>
                    <TableCell>
                        {/* Sparkline takes its width from its parent, so the cell pins one. */}
                        <div className="w-24">
                            <Sparkline
                                data={endpoint.counts}
                                color={theme.colors[0]}
                                theme={theme}
                                height={SPARKLINE_HEIGHT}
                                dashedFromIndex={
                                    incompleteTail && endpoint.counts.length >= 2
                                        ? endpoint.counts.length - 1
                                        : undefined
                                }
                            />
                        </div>
                    </TableCell>
                    <TableCell align="right" className="tabular-nums">
                        {humanFriendlyLargeNumber(endpoint.exceptions)}
                    </TableCell>
                    <TableCell align="right" className="tabular-nums">
                        <ChangeCell endpoint={endpoint} />
                    </TableCell>
                    <TableCell align="right" className="tabular-nums">
                        {humanFriendlyLargeNumber(endpoint.affectedUsers)}
                    </TableCell>
                    <TableCell align="right" className="tabular-nums">
                        {humanFriendlyLargeNumber(endpoint.issues)}
                    </TableCell>
                    <TableCell className="max-w-48">
                        <Text size="xs" variant="muted" className="block truncate font-mono">
                            {endpoint.topExceptionType ?? 'Unknown'}
                        </Text>
                    </TableCell>
                </TableRow>
            ))}
        </TableBody>
    )
}

export function EndpointTable({
    endpoints,
    loading,
    theme,
    incompleteTail,
    onSelectEndpoint,
}: {
    endpoints: Endpoint[]
    loading: boolean
    theme: ChartTheme
    incompleteTail: boolean
    onSelectEndpoint: (filters: BandFilter[]) => void
}): JSX.Element {
    const [expanded, setExpanded] = useState(false)
    const visible = expanded ? endpoints : endpoints.slice(0, COLLAPSED_ROWS)
    const hiddenCount = endpoints.length - visible.length

    return (
        <div className="flex flex-col gap-2">
            <div className="overflow-x-auto">
                <Table fullWidth>
                    <TableHeader>
                        <TableRow>
                            <TableHead expand>Endpoint</TableHead>
                            <TableHead>Trend</TableHead>
                            <TableHead align="right">Exceptions</TableHead>
                            <TableHead align="right">Change</TableHead>
                            <TableHead align="right">Users</TableHead>
                            <TableHead align="right">Issues</TableHead>
                            <TableHead>Top exception</TableHead>
                        </TableRow>
                    </TableHeader>
                    <EndpointRows
                        endpoints={visible}
                        loading={loading}
                        theme={theme}
                        incompleteTail={incompleteTail}
                        onSelectEndpoint={onSelectEndpoint}
                    />
                </Table>
            </div>
            {!loading && (hiddenCount > 0 || expanded) ? (
                <Button
                    variant="default"
                    size="sm"
                    className="self-start"
                    data-attr="error-tracking-insights-endpoints-expand"
                    onClick={() => setExpanded(!expanded)}
                >
                    {expanded ? 'Show fewer endpoints' : `Show ${hiddenCount} more`}
                </Button>
            ) : null}
        </div>
    )
}
