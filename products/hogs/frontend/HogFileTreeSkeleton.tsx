import './hogWork.scss'

import { Skeleton } from '@posthog/quill'

const depths = [0, 1, 1, 0, 1, 2, 2, 0]

export function HogFileTreeSkeleton({ label = 'Loading files' }: { label?: string }): JSX.Element {
    return (
        <div className="HogsFileTreeSkeleton" role="status" aria-label={label}>
            {depths.map((depth, index) => (
                <div key={index} className="HogsFileTreeSkeleton__row" data-depth={depth}>
                    <Skeleton className="HogsFileTreeSkeleton__icon" />
                    <Skeleton className="HogsFileTreeSkeleton__name" />
                </div>
            ))}
        </div>
    )
}
