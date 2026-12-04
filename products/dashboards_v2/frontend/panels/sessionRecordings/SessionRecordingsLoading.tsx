import './SessionRecordingsPanel.css'

import { Skeleton } from '@posthog/quill'

const NAME_WIDTHS = ['55%', '40%', '65%', '48%']

/** Mirrors a recording row: the icon grid, the name, the stats with the sort metric on the right, and the URL. */
export function SessionRecordingsLoading({ rows }: { rows: number }): JSX.Element {
    return (
        <ul className="SessionRecordings" aria-busy="true">
            {Array.from({ length: Math.min(rows, 6) }, (_, index) => (
                <li key={index} className="SessionRecordings__row SessionRecordings__row--skeleton">
                    <span className="SessionRecordings__icons">
                        {Array.from({ length: 4 }, (_, icon) => (
                            <Skeleton key={icon} className="SessionRecordings__skeletonIcon" />
                        ))}
                    </span>
                    <span className="SessionRecordings__text">
                        <Skeleton
                            className="SessionRecordings__skeletonLine"
                            style={{ width: NAME_WIDTHS[index % NAME_WIDTHS.length] }}
                        />
                        <span className="SessionRecordings__stats">
                            <Skeleton className="SessionRecordings__skeletonStat" />
                            <Skeleton className="SessionRecordings__skeletonStat" />
                            <Skeleton className="SessionRecordings__skeletonStat SessionRecordings__skeletonStat--wide" />
                            <Skeleton className="SessionRecordings__skeletonStat SessionRecordings__metric" />
                        </span>
                        <Skeleton className="SessionRecordings__skeletonLine SessionRecordings__skeletonLine--url" />
                    </span>
                </li>
            ))}
        </ul>
    )
}
