import { TZLabel } from 'lib/components/TZLabel'

export function OptionalTimeLabel({ time, fallback }: { time: string | null; fallback: string }): JSX.Element {
    // Exact times, because a relative one such as "2 hours ago" goes stale while the page stays open.
    return time ? (
        <TZLabel time={time} timestampStyle="absolute" formatDate="YYYY-MM-DD" formatTime="HH:mm" />
    ) : (
        <span className="text-secondary">{fallback}</span>
    )
}
