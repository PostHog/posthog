import './meepSidebar.scss'

import { Skeleton } from '@posthog/quill'

export function HogRowsSkeleton({ count }: { count: number }): JSX.Element {
    return (
        <div className="MeepRowsSkeleton" role="status" aria-label="Loading Hogs">
            {Array.from({ length: count }, (_, index) => (
                <div key={index} className="MeepRowsSkeleton__row">
                    <Skeleton className="MeepRowsSkeleton__portrait" />
                    <span>
                        <Skeleton className="MeepRowsSkeleton__title" />
                        <Skeleton className="MeepRowsSkeleton__line" />
                    </span>
                </div>
            ))}
        </div>
    )
}
