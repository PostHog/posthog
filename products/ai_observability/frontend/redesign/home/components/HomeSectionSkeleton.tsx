import { LemonSkeleton } from '@posthog/lemon-ui'

export interface HomeSectionSkeletonProps {
    rows: number
    /** Each row's height, as a Tailwind height class, to match the rows that replace it. */
    rowHeight: string
}

export function HomeSectionSkeleton({ rows, rowHeight }: HomeSectionSkeletonProps): JSX.Element {
    return (
        <div className="flex flex-col gap-3">
            {Array.from({ length: rows }, (_, index) => (
                <LemonSkeleton key={index} className={`${rowHeight} w-full`} />
            ))}
        </div>
    )
}
