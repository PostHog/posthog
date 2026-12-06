import { RotateCw } from 'lucide-react'

import { Button, Card, cn, Skeleton, Text } from '@posthog/quill'

import type { HomeBriefing, HomeMetric } from '../../../apps/home-data'
import { KPI_TILE_COUNT, kpiMetrics, LISTENING_LABELS, NO_VALUE } from './briefing-format'
import { KpiTile } from './KpiTile'
import type { HomeSectionState } from './useBriefing'

export interface KpiStripProps {
    briefing: HomeBriefing | null
    state: HomeSectionState
    listening: boolean
    onAsk: (metric: HomeMetric) => void
    onRetry?: () => void
}

function gridColumns(count: number): string {
    return count > 3 ? 'grid-cols-2 @3xl:grid-cols-5' : 'grid-cols-1 @md:grid-cols-3'
}

// With two columns, an odd last tile spans both so no empty cell shows the divider color.
function cellSpan(index: number, count: number): string | undefined {
    return count > 3 && count % 2 === 1 && index === count - 1 ? 'col-span-2 @3xl:col-span-1' : undefined
}

export function KpiStrip({ briefing, state, listening, onAsk, onRetry }: KpiStripProps): JSX.Element {
    if (state === 'error' && !listening) {
        return (
            <section aria-label="Key numbers" className="@container">
                <Card size="sm" className="flex-row flex-wrap items-center justify-between gap-2 px-4">
                    <Text size="sm" variant="muted" render={<span />}>
                        Couldn't load your key numbers.
                    </Text>
                    {onRetry ? (
                        <Button variant="outline" size="sm" onClick={onRetry}>
                            <RotateCw data-icon="inline-start" aria-hidden />
                            Try again
                        </Button>
                    ) : null}
                </Card>
            </section>
        )
    }

    const metrics = briefing ? kpiMetrics(briefing) : []
    const labels = metrics.length ? metrics.map((metric) => metric.label) : LISTENING_LABELS
    const count = listening ? labels.length : briefing ? metrics.length : KPI_TILE_COUNT.web

    return (
        <section aria-label="Key numbers" aria-busy={state === 'loading'} className="@container">
            <Card size="sm" className="gap-0 py-0">
                <div
                    className={cn(
                        'grid gap-px bg-border transition-opacity motion-reduce:transition-none',
                        gridColumns(count),
                        state === 'loading' && briefing && !listening && 'opacity-60'
                    )}
                >
                    {listening
                        ? labels.map((label, index) => (
                              <div
                                  key={label}
                                  className={cn(
                                      'flex min-w-0 flex-col gap-1.5 bg-card px-4 py-3',
                                      cellSpan(index, count)
                                  )}
                              >
                                  <Text size="xs" variant="muted" render={<span />} className="truncate">
                                      {label}
                                  </Text>
                                  <span className="text-2xl font-semibold tracking-tight text-muted-foreground">
                                      {NO_VALUE}
                                  </span>
                                  <span aria-hidden className="flex h-8 items-center">
                                      <span className="w-full border-t border-dashed border-border" />
                                  </span>
                              </div>
                          ))
                        : briefing
                          ? metrics.map((metric, index) => (
                                <KpiTile
                                    key={metric.key}
                                    metric={metric}
                                    days={briefing.days}
                                    className={cellSpan(index, count)}
                                    onAsk={() => onAsk(metric)}
                                />
                            ))
                          : Array.from({ length: count }, (_, index) => (
                                <div
                                    key={index}
                                    className={cn('flex flex-col gap-1.5 bg-card px-4 py-3', cellSpan(index, count))}
                                >
                                    <Skeleton className="my-0.5 h-3 w-16 motion-reduce:animate-none" />
                                    <Skeleton className="my-1 h-6 w-20 motion-reduce:animate-none" />
                                    <Skeleton className="h-8 w-full motion-reduce:animate-none" />
                                </div>
                            ))}
                </div>
                {listening ? (
                    <Text size="xs" variant="muted" className="border-t border-border px-4 py-2">
                        These start counting at your first event.
                    </Text>
                ) : null}
            </Card>
        </section>
    )
}
