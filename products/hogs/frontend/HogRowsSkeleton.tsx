import './hogsSidebar.scss'

import { Skeleton } from '@posthog/quill'

export function HogRowsSkeleton({ count }: { count: number }): JSX.Element {
    return (
        <div className="HogsRowsSkeleton" role="status" aria-label="Loading Hogs">
            {Array.from({ length: count }, (_, index) => (
                <div key={index} className="HogsRowsSkeleton__row">
                    <Skeleton className="HogsRowsSkeleton__portrait" />
                    <span>
                        <Skeleton className="HogsRowsSkeleton__title" />
                        <Skeleton className="HogsRowsSkeleton__line" />
                    </span>
                </div>
            ))}
        </div>
    )
}
