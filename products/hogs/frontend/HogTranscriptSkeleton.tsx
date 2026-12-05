import './hogsWorkspace.scss'

import { Skeleton } from '@posthog/quill'

export function HogTranscriptSkeleton({ label }: { label: string }): JSX.Element {
    return (
        <div className="HogsTranscriptSkeleton" role="status" aria-label={label}>
            <Skeleton className="HogsDeskSkeleton__bubble" />
            <Skeleton className="HogsDeskSkeleton__text" />
            <Skeleton className="HogsDeskSkeleton__text HogsDeskSkeleton__text--short" />
            <Skeleton className="HogsDeskSkeleton__text" />
            <Skeleton className="HogsDeskSkeleton__bubble" />
            <Skeleton className="HogsDeskSkeleton__text HogsDeskSkeleton__text--short" />
        </div>
    )
}
