import { Pause, Play } from 'lucide-react'
import { useId } from 'react'

import { Button, Card, Dot, Heading, Skeleton, Text } from '@posthog/quill'

import { OpenLinkButton } from '../OpenLinkButton'
import { type HomeTrack, trackAction } from '../track'
import { useNow } from '../useNow'
import { isLocalhostUrl } from './activity-feed'
import { ActivityRow } from './ActivityRow'
import type { LatestEvents, LatestEventsStatus } from './useLatestEvents'

const STATUS_LABELS: Record<LatestEventsStatus, string> = {
    loading: 'Loading',
    live: 'Live',
    paused: 'Paused',
    error: "Couldn't refresh. Trying again.",
    unsupported: 'Not available in this chat app',
}

export interface ActivityTailProps {
    feed: LatestEvents
    listening: boolean
    onOpen: (url: string) => void
    track: HomeTrack
}

export function ActivityTail({ feed, listening, onOpen, track }: ActivityTailProps): JSX.Element {
    const headingId = useId()
    const now = useNow(15_000)
    const { events, newIds, status, url, firstEvent } = feed
    const live = status === 'live'
    const youId = firstEvent && isLocalhostUrl(firstEvent.url) ? firstEvent.uuid : null
    const arrivals = events.filter((event) => newIds.has(event.uuid)).map((event) => event.uuid)

    return (
        <section aria-labelledby={headingId} className="@container">
            <Card size="sm" className="gap-0 py-0">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b border-border px-4 py-2.5">
                    <div className="flex min-w-0 flex-auto items-center gap-2.5">
                        <Heading size="sm" render={<h2 id={headingId} />} className="shrink-0">
                            Latest activity
                        </Heading>
                        <span role="status" className="flex min-w-0 items-center gap-1.5">
                            <Dot variant={live ? 'success' : 'default'} pulse={live} aria-hidden />
                            <Text size="xs" variant="muted" render={<span />} className="truncate">
                                {STATUS_LABELS[status]}
                            </Text>
                        </span>
                    </div>
                    <div className="flex items-center gap-2">
                        {status !== 'unsupported' ? (
                            <Button
                                variant="outline"
                                size="sm"
                                onClick={() => {
                                    trackAction(track, 'pause_activity', { paused: status !== 'paused' })
                                    if (status === 'paused') {
                                        feed.resume()
                                    } else {
                                        feed.pause()
                                    }
                                }}
                            >
                                {status === 'paused' ? (
                                    <Play data-icon="inline-start" aria-hidden />
                                ) : (
                                    <Pause data-icon="inline-start" aria-hidden />
                                )}
                                {status === 'paused' ? 'Resume' : 'Pause'}
                            </Button>
                        ) : null}
                        {url ? (
                            <OpenLinkButton
                                url={url}
                                onOpen={(link) => {
                                    trackAction(track, 'open_activity')
                                    onOpen(link)
                                }}
                            />
                        ) : null}
                    </div>
                </div>
                {events.length > 0 ? (
                    <ol aria-label="Events, newest first" className="max-h-96 divide-y divide-border overflow-y-auto">
                        {events.map((event) => {
                            const arrivalIndex = arrivals.indexOf(event.uuid)
                            return (
                                <ActivityRow
                                    key={event.uuid}
                                    event={event}
                                    now={now}
                                    arrivalIndex={arrivalIndex === -1 ? null : arrivalIndex}
                                    probablyYou={event.uuid === youId}
                                />
                            )
                        })}
                    </ol>
                ) : status === 'unsupported' ? (
                    <Text size="sm" variant="muted" className="px-4 py-3">
                        Open PostHog to see your latest events.
                    </Text>
                ) : listening ? (
                    <div className="flex flex-col items-center gap-3 px-6 py-12 text-center">
                        <Dot variant={live ? 'success' : 'default'} pulse={live} aria-hidden className="scale-150" />
                        <div className="flex flex-col gap-1">
                            <Text size="sm" weight="medium">
                                Waiting for your first event.
                            </Text>
                            <Text size="xs" variant="muted">
                                It shows up here within seconds.
                            </Text>
                        </div>
                    </div>
                ) : status === 'loading' ? (
                    <div aria-hidden className="flex flex-col divide-y divide-border">
                        {Array.from({ length: 4 }, (_, index) => (
                            <div key={index} className="flex items-center gap-3 px-4 py-2.5">
                                <Skeleton className="h-3 w-12 motion-reduce:animate-none" />
                                <Skeleton className="h-3 w-24 motion-reduce:animate-none" />
                                <Skeleton className="h-3 flex-1 motion-reduce:animate-none" />
                            </div>
                        ))}
                    </div>
                ) : (
                    <Text size="sm" variant="muted" className="px-4 py-3">
                        No events yet.
                    </Text>
                )}
            </Card>
        </section>
    )
}
