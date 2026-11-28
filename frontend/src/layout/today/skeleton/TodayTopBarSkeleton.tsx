import { TODAY_RAIL_WIDTH } from '../todayShellSizes'
import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

export function TodayTopBarSkeleton({ className = '' }: { className?: string }): JSX.Element {
    const phase = useTodaySkeletonPhase()
    return (
        <div
            data-quill
            aria-hidden
            className={`grid h-10 grid-cols-[var(--today-rail-width)_minmax(max-content,1fr)_minmax(10rem,36rem)_minmax(max-content,1fr)] items-center bg-[var(--chrome)] pe-2 ${className}`}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ ...phase, '--today-rail-width': `${TODAY_RAIL_WIDTH}px` } as React.CSSProperties}
        >
            {/* The org logo is a 28px tile, centered in TodayOrgMenu's 40px button. */}
            <div className="flex translate-y-1 justify-center">
                <div className={`${TODAY_SKELETON} size-7`} />
            </div>
            <div className="flex items-center gap-2 ps-2">
                <div className={`${TODAY_SKELETON} size-5 rounded-sm`} />
                <div className={`${TODAY_SKELETON} h-4 w-36`} />
            </div>
            <div className="mx-2">
                <div className={`${TODAY_SKELETON} h-7 w-full`} />
            </div>
            <div className="flex items-center justify-end gap-1.5">
                <div className={`${TODAY_SKELETON} size-5`} />
                <div className={`${TODAY_SKELETON} h-7 w-26`} />
            </div>
        </div>
    )
}
