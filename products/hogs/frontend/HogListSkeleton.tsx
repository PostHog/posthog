import './hogWork.scss'

import { Skeleton } from '@posthog/quill'

export function HogListSkeleton({ label, rows = 6 }: { label: string; rows?: number }): JSX.Element {
    return (
        <div className="HogsListSkeleton" role="status" aria-label={label}>
            <Skeleton className="HogsListSkeleton__heading" />
            {Array.from({ length: rows }, (_, index) => (
                <div key={index} className="HogsListSkeleton__row">
                    <Skeleton className="HogsListSkeleton__mark" />
                    <Skeleton className="HogsListSkeleton__title" />
                    <Skeleton className="HogsListSkeleton__meta" />
                </div>
            ))}
        </div>
    )
}
