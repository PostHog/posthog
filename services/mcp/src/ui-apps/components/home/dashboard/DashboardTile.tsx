import { Maximize2, RotateCw } from 'lucide-react'
import type { CSSProperties } from 'react'

import { Button, Card, cn, Skeleton, Spinner, Text } from '@posthog/quill'

import { refreshedAgo } from '../home-view'
import { OpenLinkButton } from '../OpenLinkButton'
import { tileChartKind, type TilePlacement } from './dashboard-layout'
import { TILE_FAILED, TILE_TIMED_OUT } from './tile-loader'
import { TileChart } from './TileChart'
import type { DashboardTileView } from './useHomeDashboard'

export function DashboardTile({
    view,
    placement,
    narrowOrder,
    now,
    expanded,
    onExpand,
    onRetry,
    onOpen,
}: {
    view: DashboardTileView
    placement: TilePlacement
    narrowOrder: number
    now: number
    expanded: boolean
    onExpand: () => void
    onRetry: () => void
    onOpen: (url: string) => void
}): JSX.Element {
    const { tile, load } = view
    const style = {
        '--tile-column': placement.column,
        '--tile-rows': `span ${placement.rows}`,
        '--tile-narrow-rows': `span ${placement.narrowRows}`,
        '--tile-order': narrowOrder,
    } as CSSProperties
    const frame = cn(
        'order-(--tile-order) min-h-0 gap-0 py-0 [grid-row:var(--tile-narrow-rows)] @3xl:order-none @3xl:[grid-column:var(--tile-column)] @3xl:[grid-row:var(--tile-rows)]',
        expanded && 'ring-2 ring-ring @max-3xl:hidden'
    )

    if (tile.kind === 'text') {
        return (
            <Card size="sm" style={style} className={frame}>
                <Text size="sm" className="h-full overflow-auto px-3 py-2.5 break-words whitespace-pre-wrap">
                    {tile.text}
                </Text>
            </Card>
        )
    }

    const ready = load?.ready ?? null
    const kind = ready ? tileChartKind(ready) : null
    const chartKind = kind === 'unsupported' ? null : kind
    const computing = load?.status === 'computing'
    const busy = computing || load?.updating === true
    const note = computing
        ? load?.slow
            ? 'Still calculating'
            : 'Calculating'
        : load?.updating
          ? 'Updating'
          : refreshedAgo(ready?.last_refresh ?? null, now)
    const failure = load?.status === 'error' ? load.error : null

    const header = (
        <>
            <span className="min-w-0 truncate text-sm font-medium text-foreground">{tile.name}</span>
            <span className="flex min-w-0 items-center justify-end gap-1 overflow-hidden text-xs text-muted-foreground">
                {busy ? <Spinner aria-hidden className="size-3 shrink-0" /> : null}
                {note ? (
                    <span className="sr-only @xs/tile:not-sr-only @xs/tile:min-w-0 @xs/tile:truncate">{note}</span>
                ) : null}
            </span>
        </>
    )

    return (
        <Card size="sm" style={style} className={cn(frame, '@container/tile')}>
            {chartKind ? (
                <button
                    type="button"
                    onClick={onExpand}
                    aria-expanded={expanded}
                    className="group/expand grid min-h-9 w-full min-w-0 grid-cols-[minmax(0,max-content)_minmax(0,1fr)_auto] items-center gap-2 px-3 py-2 text-left outline-none transition-colors hover:bg-fill-hover focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none"
                >
                    {header}
                    <Maximize2
                        aria-hidden
                        className="size-3.5 shrink-0 text-muted-foreground group-hover/expand:text-foreground"
                    />
                    <span className="sr-only">Expand</span>
                </button>
            ) : (
                <div className="grid min-h-9 w-full min-w-0 grid-cols-[minmax(0,max-content)_minmax(0,1fr)] items-center gap-2 px-3 py-2">
                    {header}
                </div>
            )}
            <div className="min-h-0 flex-1 px-3 pb-3">
                {ready && kind === 'unsupported' ? (
                    <div className="flex h-full flex-col items-start justify-center gap-2">
                        <Text size="xs" variant="muted">
                            This chart type opens in PostHog.
                        </Text>
                        {tile.url ? <OpenLinkButton url={tile.url} onOpen={onOpen} /> : null}
                    </div>
                ) : ready && chartKind ? (
                    <div className="flex h-full min-h-0 flex-col gap-1">
                        {failure !== null ? (
                            <Text size="xs" variant="destructive" className="flex items-center gap-2">
                                Couldn't refresh this chart.
                                <Button variant="link" size="inline" onClick={onRetry}>
                                    Try again
                                </Button>
                            </Text>
                        ) : ready.truncated ? (
                            <Text size="xs" variant="muted" className="truncate">
                                Showing part of the data.
                            </Text>
                        ) : null}
                        <div className="min-h-0 flex-1">
                            <TileChart result={ready} kind={chartKind} expanded={false} />
                        </div>
                    </div>
                ) : failure !== null ? (
                    <div className="flex h-full min-h-0 flex-col items-start justify-center gap-2 overflow-hidden">
                        <Text size="sm" weight="medium">
                            {failure === TILE_TIMED_OUT ? TILE_TIMED_OUT : TILE_FAILED}
                        </Text>
                        {failure && failure !== TILE_TIMED_OUT && failure !== TILE_FAILED ? (
                            <Text size="xs" variant="muted" className="line-clamp-2">
                                {failure}
                            </Text>
                        ) : null}
                        <div className="flex flex-wrap gap-2">
                            <Button variant="outline" size="sm" onClick={onRetry}>
                                <RotateCw data-icon="inline-start" aria-hidden />
                                Try again
                            </Button>
                            {tile.url ? <OpenLinkButton url={tile.url} onOpen={onOpen} /> : null}
                        </div>
                    </div>
                ) : (
                    <Skeleton className="h-full w-full motion-reduce:animate-none" />
                )}
            </div>
        </Card>
    )
}
