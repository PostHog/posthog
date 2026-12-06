import { Badge, cn } from '@posthog/quill'

import type { HomeEvent } from '../../../apps/home-data'
import { countryFlag, countryName, eventLabel, timeAgo, urlPath } from './activity-feed'

const ARRIVAL_DELAYS = ['delay-0', 'delay-40', 'delay-80', 'delay-120', 'delay-160', 'delay-200']

export function ActivityRow({
    event,
    now,
    arrivalIndex,
    probablyYou,
}: {
    event: HomeEvent
    now: number
    // Position among the rows that just arrived, or null for a row that was already on screen.
    arrivalIndex: number | null
    probablyYou: boolean
}): JSX.Element {
    const path = urlPath(event.url)
    const flag = countryFlag(event.country_code)
    const country = countryName(event.country_code)
    const place = event.city ?? country
    const device = [event.browser, event.os].filter(Boolean).join(' · ')

    return (
        <li
            className={cn(
                'grid grid-cols-[minmax(0,1fr)_auto] items-baseline gap-x-3 gap-y-0.5 px-4 py-2 text-xs @3xl:grid-cols-[4.5rem_minmax(0,11rem)_minmax(0,1fr)_minmax(0,10rem)_minmax(0,11rem)]',
                arrivalIndex !== null &&
                    'transition-[opacity,translate,background-color] duration-500 ease-out starting:-translate-y-1 starting:bg-fill-selected starting:opacity-0 motion-reduce:transition-none',
                arrivalIndex !== null && ARRIVAL_DELAYS[Math.min(arrivalIndex, ARRIVAL_DELAYS.length - 1)]
            )}
        >
            <span translate="no" className="col-start-1 row-start-1 flex min-w-0 items-center gap-1.5 @3xl:col-start-2">
                <span className="truncate font-medium text-foreground">{eventLabel(event.event)}</span>
                {probablyYou ? <Badge variant="info">Probably you</Badge> : null}
            </span>
            <time
                dateTime={event.timestamp}
                className="col-start-2 row-start-1 text-right text-muted-foreground tabular-nums @3xl:col-start-1 @3xl:text-left"
            >
                {timeAgo(event.timestamp, now)}
            </time>
            <span translate="no" className="col-span-2 flex min-w-0 gap-x-3 text-muted-foreground @3xl:contents">
                <span title={event.url ?? undefined} className="min-w-0 truncate @3xl:col-start-3 @3xl:row-start-1">
                    {path}
                </span>
                <span
                    title={[event.city, country].filter(Boolean).join(', ') || undefined}
                    className="max-w-40 shrink-0 truncate @3xl:col-start-4 @3xl:row-start-1 @3xl:max-w-none"
                >
                    {flag && place ? `${flag} ${place}` : (place ?? flag)}
                </span>
                <span className="hidden truncate @md:inline @3xl:col-start-5 @3xl:row-start-1">{device}</span>
            </span>
        </li>
    )
}
