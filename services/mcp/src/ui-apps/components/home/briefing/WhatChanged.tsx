import { useId } from 'react'

import { Card, CardContent, cn, Heading, Skeleton, Text } from '@posthog/quill'

import type { HomeBriefing, HomeHighlight } from '../../../apps/home-data'
import { type HomeTrack, trackAction } from '../track'
import { HighlightCard } from './HighlightCard'
import type { HomeSectionState } from './useBriefing'

const HIGHLIGHT_LIMIT = 3

export interface WhatChangedProps {
    briefing: HomeBriefing | null
    state: HomeSectionState
    onAsk: (highlight: HomeHighlight) => void
    onOpen: (url: string) => void
    track: HomeTrack
}

export function WhatChanged({ briefing, state, onAsk, onOpen, track }: WhatChangedProps): JSX.Element {
    const headingId = useId()
    const highlights = briefing?.highlights.slice(0, HIGHLIGHT_LIMIT) ?? []

    return (
        <section aria-labelledby={headingId} aria-busy={state === 'loading'} className="@container flex flex-col gap-3">
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                <Heading size="base" render={<h2 id={headingId} />} className="shrink-0">
                    What changed
                </Heading>
                {briefing && state !== 'error' ? (
                    <Text size="xs" variant="muted" render={<span />} className="min-w-0">
                        {briefing.period_label}
                    </Text>
                ) : null}
            </div>
            {state === 'error' ? (
                <Text size="sm" variant="muted">
                    Couldn't load what changed.
                </Text>
            ) : !briefing ? (
                <div className="grid gap-3 @3xl:grid-cols-3">
                    {Array.from({ length: HIGHLIGHT_LIMIT }, (_, index) => (
                        <Card key={index} size="sm">
                            <CardContent className="flex flex-col gap-2">
                                <Skeleton className="h-4 w-32 motion-reduce:animate-none" />
                                <Skeleton className="h-6 w-20 motion-reduce:animate-none" />
                                <Skeleton className="h-3 w-40 motion-reduce:animate-none" />
                                <Skeleton className="mt-1 h-6 w-28 motion-reduce:animate-none" />
                            </CardContent>
                        </Card>
                    ))}
                </div>
            ) : highlights.length === 0 ? (
                <Text size="sm" variant="muted">
                    Nothing stood out in the last {briefing.days} days.
                </Text>
            ) : (
                <div
                    className={cn(
                        'grid gap-3 transition-opacity @3xl:grid-cols-3 motion-reduce:transition-none',
                        state === 'loading' && 'opacity-60'
                    )}
                >
                    {highlights.map((highlight) => (
                        <HighlightCard
                            key={highlight.id}
                            highlight={highlight}
                            onAsk={() => onAsk(highlight)}
                            onOpen={(url) => {
                                trackAction(track, 'open_highlight', { kind: highlight.kind })
                                onOpen(url)
                            }}
                        />
                    ))}
                </div>
            )}
        </section>
    )
}
