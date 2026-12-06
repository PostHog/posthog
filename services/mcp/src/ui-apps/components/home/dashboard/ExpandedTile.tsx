import { MessageSquare, RotateCw, X } from 'lucide-react'
import { type CSSProperties, useEffect, useId, useRef } from 'react'

import { Button, Card, Heading, Skeleton, Text } from '@posthog/quill'

import { refreshedAgo } from '../home-view'
import { OpenLinkButton } from '../OpenLinkButton'
import { tileChartKind } from './dashboard-layout'
import { TileChart } from './TileChart'
import type { DashboardTileView } from './useHomeDashboard'

export function ExpandedTile({
    view,
    narrowOrder,
    now,
    onClose,
    onAsk,
    onRefresh,
    onOpen,
}: {
    view: DashboardTileView
    narrowOrder: number
    now: number
    onClose: () => void
    onAsk: () => void
    onRefresh: () => void
    onOpen: (url: string) => void
}): JSX.Element {
    const headingId = useId()
    const panelRef = useRef<HTMLDivElement>(null)
    const { tile, load } = view
    const ready = load?.ready ?? null
    const kind = ready ? tileChartKind(ready) : null
    const busy = load?.status === 'computing' || load?.updating === true
    const refreshed = busy ? 'Updating' : refreshedAgo(ready?.last_refresh ?? null, now)

    useEffect(() => {
        panelRef.current?.focus()
    }, [tile.id])

    return (
        <Card
            ref={panelRef}
            size="sm"
            role="region"
            aria-labelledby={headingId}
            tabIndex={-1}
            onKeyDown={(event) => {
                if (event.key === 'Escape') {
                    onClose()
                }
            }}
            style={{ '--tile-order': narrowOrder } as CSSProperties}
            className="order-(--tile-order) col-span-full row-span-8 gap-0 py-0 outline-none @3xl:order-none"
        >
            <div className="flex flex-wrap items-start gap-x-4 gap-y-2 border-b border-border px-4 py-3">
                <div className="flex min-w-0 flex-1 basis-60 flex-col gap-0.5">
                    <Heading size="sm" render={<h3 id={headingId} />} className="truncate">
                        {tile.name}
                    </Heading>
                    {tile.description ? (
                        <Text size="xs" variant="muted" className="line-clamp-2">
                            {tile.description}
                        </Text>
                    ) : null}
                    {refreshed ? (
                        <Text size="xs" variant="muted">
                            {refreshed}
                        </Text>
                    ) : null}
                    {ready?.truncated ? (
                        <Text size="xs" variant="muted">
                            {tile.url
                                ? 'Showing part of the data. Open in PostHog to see all of it.'
                                : 'Showing part of the data.'}
                        </Text>
                    ) : null}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <Button variant="outline" size="sm" onClick={onAsk}>
                        <MessageSquare data-icon="inline-start" aria-hidden />
                        Ask about this
                    </Button>
                    <Button variant="outline" size="sm" onClick={onRefresh} loading={busy}>
                        <RotateCw data-icon="inline-start" aria-hidden />
                        Refresh
                    </Button>
                    {tile.url ? <OpenLinkButton url={tile.url} onOpen={onOpen} /> : null}
                    <Button variant="default" size="icon-sm" onClick={onClose} aria-label="Close">
                        <X aria-hidden />
                    </Button>
                </div>
            </div>
            <div className="min-h-0 flex-1 p-4">
                {ready && kind && kind !== 'unsupported' ? (
                    <TileChart result={ready} kind={kind} expanded />
                ) : (
                    <Skeleton className="h-full w-full motion-reduce:animate-none" />
                )}
            </div>
        </Card>
    )
}
