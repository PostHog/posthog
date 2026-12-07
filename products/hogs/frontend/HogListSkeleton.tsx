import './hogWork.scss'

import { Skeleton } from '@posthog/quill'

export function HogListSkeleton({ label }: { label: string }): JSX.Element {
    return (
        <div className="HogsListSkeleton" role="status" aria-label={label}>
            <Skeleton className="HogsListSkeleton__heading" />
            {Array.from({ length: 6 }, (_, index) => (
                <div key={index} className="HogsListSkeleton__row">
                    <Skeleton className="HogsListSkeleton__mark" />
                    <Skeleton className="HogsListSkeleton__title" />
                    <Skeleton className="HogsListSkeleton__meta" />
                </div>
            ))}
        </div>
    )
}
