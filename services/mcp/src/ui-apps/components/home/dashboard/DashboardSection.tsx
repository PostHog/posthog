import { RotateCw } from 'lucide-react'
import { Fragment, type ReactNode, useId, useState } from 'react'

import { Button, Card, cn, Heading, Skeleton, Text } from '@posthog/quill'

import type { HomeTile } from '../../../apps/home-data'
import { OpenLinkButton } from '../OpenLinkButton'
import { type HomeTrack, trackAction } from '../track'
import { useNow } from '../useNow'
import { expandedPanelAfter, tilePlacement } from './dashboard-layout'
import { DashboardPicker } from './DashboardPicker'
import { DashboardTile } from './DashboardTile'
import { ExpandedTile } from './ExpandedTile'
import type { HomeDashboardState } from './useHomeDashboard'

const LOADING_TILES = 4

export interface DashboardSectionProps {
    dashboard: HomeDashboardState
    onAskTile: (tile: HomeTile) => void
    onOpen: (url: string) => void
    track: HomeTrack
    // Shown in place of the section when there is no dashboard to draw, such as the saved insights gallery.
    fallback?: ReactNode
}

export function DashboardSection({
    dashboard,
    onAskTile,
    onOpen,
    track,
    fallback,
}: DashboardSectionProps): JSX.Element {
    const headingId = useId()
    const now = useNow(60_000)
    const [expanded, setExpanded] = useState<{ dashboardId: number; tileId: number } | null>(null)
    const { state, dashboard: shown, switchingTo, tiles, moreTiles } = dashboard

    if (state === 'unsupported' || (state === 'ready' && !shown)) {
        return <>{fallback ?? null}</>
    }

    const title = shown?.name ?? switchingTo?.name ?? null
    const expandedIndex =
        shown && expanded?.dashboardId === shown.id ? tiles.findIndex(({ tile }) => tile.id === expanded.tileId) : -1
    const expandedView = expandedIndex === -1 ? null : tiles[expandedIndex]
    const panelAfter =
        expandedIndex === -1
            ? -1
            : expandedPanelAfter(
                  tiles.map(({ tile }) => tile),
                  expandedIndex
              )

    const open = (action: 'open_dashboard' | 'open_tile', url: string): void => {
        trackAction(track, action)
        onOpen(url)
    }

    return (
        <section aria-labelledby={headingId} aria-busy={state === 'loading'} className="@container flex flex-col gap-3">
            <div className="flex min-h-7 min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
                <div className="flex min-w-0 flex-1 items-center gap-1">
                    {title || state === 'error' ? (
                        <Heading size="base" render={<h2 id={headingId} />} className="truncate">
                            {title ?? 'Dashboard'}
                        </Heading>
                    ) : (
                        <>
                            <Heading size="base" render={<h2 id={headingId} />} className="sr-only">
                                Dashboard
                            </Heading>
                            <Skeleton className="h-5 w-40 motion-reduce:animate-none" />
                        </>
                    )}
                    {shown ? (
                        <DashboardPicker
                            dashboards={dashboard.dashboards}
                            current={shown}
                            onSwitch={(next) => {
                                trackAction(track, 'switch_dashboard', { pinned: next.pinned })
                                setExpanded(null)
                                dashboard.switchDashboard(next.id)
                            }}
                        />
                    ) : null}
                </div>
                {shown ? <OpenLinkButton url={shown.url} onOpen={(url) => open('open_dashboard', url)} /> : null}
            </div>

            {state === 'error' ? (
                <>
                    <Card size="sm" className="flex-row flex-wrap items-center justify-between gap-2 px-4">
                        <Text size="sm" variant="muted" render={<span />}>
                            Couldn't load your dashboard.
                        </Text>
                        <Button variant="outline" size="sm" onClick={dashboard.retry}>
                            <RotateCw data-icon="inline-start" aria-hidden />
                            Try again
                        </Button>
                    </Card>
                    {fallback}
                </>
            ) : state === 'loading' ? (
                <div aria-hidden className="grid auto-rows-[3.5rem] grid-cols-1 gap-3 @3xl:grid-cols-12">
                    {Array.from({ length: LOADING_TILES }, (_, index) => (
                        <Card
                            key={index}
                            size="sm"
                            className={cn(
                                'row-span-4 gap-0 py-0 @3xl:col-span-6 @3xl:row-span-5',
                                index >= 2 && '@max-3xl:hidden'
                            )}
                        >
                            <div className="flex min-h-9 items-center px-3 py-2">
                                <Skeleton className="h-3.5 w-36 motion-reduce:animate-none" />
                            </div>
                            <div className="min-h-0 flex-1 px-3 pb-3">
                                <Skeleton className="h-full w-full motion-reduce:animate-none" />
                            </div>
                        </Card>
                    ))}
                </div>
            ) : tiles.length === 0 ? (
                <Text size="sm" variant="muted">
                    This dashboard has no charts yet. Ask in the chat to add some.
                </Text>
            ) : (
                <div className="grid auto-rows-[3.5rem] grid-cols-1 gap-3 @3xl:grid-cols-12">
                    {tiles.map((view, index) => (
                        <Fragment key={view.tile.id}>
                            <DashboardTile
                                view={view}
                                placement={tilePlacement(view.tile)}
                                narrowOrder={index * 2}
                                now={now}
                                expanded={index === expandedIndex}
                                onExpand={() => {
                                    if (!shown) {
                                        return
                                    }
                                    const opening = index !== expandedIndex
                                    if (opening) {
                                        trackAction(track, 'expand_tile')
                                    }
                                    setExpanded(opening ? { dashboardId: shown.id, tileId: view.tile.id } : null)
                                }}
                                onRetry={() => {
                                    if (view.tile.insight_id !== null) {
                                        trackAction(track, 'retry_tile')
                                        dashboard.retryTile(view.tile.insight_id)
                                    }
                                }}
                                onOpen={(url) => open('open_tile', url)}
                            />
                            {expandedView && index === panelAfter ? (
                                <ExpandedTile
                                    view={expandedView}
                                    narrowOrder={expandedIndex * 2 + 1}
                                    now={now}
                                    onClose={() => setExpanded(null)}
                                    onAsk={() => onAskTile(expandedView.tile)}
                                    onRefresh={() => {
                                        if (expandedView.tile.insight_id !== null) {
                                            trackAction(track, 'refresh', { via: 'tile' })
                                            dashboard.refreshTile(expandedView.tile.insight_id)
                                        }
                                    }}
                                    onOpen={(url) => open('open_tile', url)}
                                />
                            ) : null}
                        </Fragment>
                    ))}
                </div>
            )}

            {state === 'ready' && shown && moreTiles > 0 ? (
                <div>
                    <OpenLinkButton url={shown.url} onOpen={(url) => open('open_dashboard', url)}>
                        {moreTiles} more in PostHog
                    </OpenLinkButton>
                </div>
            ) : null}
        </section>
    )
}
