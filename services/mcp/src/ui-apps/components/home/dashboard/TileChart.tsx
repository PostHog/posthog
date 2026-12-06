import { cn, Text } from '@posthog/quill'

import { FunnelVisualizer } from '../../FunnelVisualizer'
import { QueryVisualization } from '../../QueryVisualization'
import { TrendsVisualizer } from '../../TrendsVisualizer'
import type { FunnelResult, FunnelsQuery, TrendsQuery, TrendsResult } from '../../types'
import { formatMetricValue } from '../briefing/briefing-format'
import { boldNumberValue, hasResults, type TileChartKind } from './dashboard-layout'
import type { ReadyTileResult } from './tile-loader'

// The visualizers wrap their chart in a plain block; stretching that wrapper lets the chart fill the tile.
const FILL = 'h-full min-h-0 *:flex *:h-full *:min-h-0 *:flex-col'

export function TileChart({
    result,
    kind,
    expanded,
}: {
    result: ReadyTileResult
    kind: Exclude<TileChartKind, 'unsupported'>
    expanded: boolean
}): JSX.Element {
    if (!hasResults(result)) {
        return (
            <div className="flex h-full items-center justify-center">
                <Text size="xs" variant="muted">
                    No data for this time range.
                </Text>
            </div>
        )
    }
    switch (kind) {
        case 'number':
            return (
                <div className="flex h-full items-center justify-center">
                    <span
                        translate="no"
                        className={cn(
                            'font-semibold tracking-tight text-foreground tabular-nums',
                            expanded ? 'text-6xl' : 'text-4xl'
                        )}
                    >
                        {formatMetricValue(boldNumberValue(result.results), 'number')}
                    </span>
                </div>
            )
        case 'trends':
            return (
                <div className={FILL}>
                    <TrendsVisualizer
                        key={JSON.stringify(result.query)}
                        query={(result.query ?? undefined) as TrendsQuery | undefined}
                        results={result.results as TrendsResult}
                        showControls={expanded}
                        showTitle={false}
                        showLegend={expanded}
                        chartClassName="min-h-0 flex-1"
                    />
                </div>
            )
        case 'funnel':
            return (
                <div className={FILL}>
                    <FunnelVisualizer
                        query={result.query as unknown as FunnelsQuery}
                        results={result.results as FunnelResult}
                        showTitle={false}
                        chartClassName="min-h-0 flex-1"
                    />
                </div>
            )
        default:
            return (
                <div className="h-full min-h-0 overflow-auto">
                    <QueryVisualization
                        data={{ query: result.query, results: result.results, columns: result.columns ?? undefined }}
                    />
                </div>
            )
    }
}
