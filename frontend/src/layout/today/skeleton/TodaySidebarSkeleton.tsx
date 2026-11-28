import { TodayPaneSkeleton } from './TodayPaneSkeleton'
import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

export function TodaySidebarSkeleton({ width, className = '' }: { width: number; className?: string }): JSX.Element {
    const phase = useTodaySkeletonPhase()
    return (
        <div
            data-quill
            aria-hidden
            className={`relative flex min-w-0 flex-col overflow-hidden rounded-tl-[var(--today-frame-radius,var(--radius))] bg-surface-primary ${className}`}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ ...phase, width }}
        >
            {/* An overlay like the real sidebar's, so the border takes no space. */}
            <div className="pointer-events-none absolute inset-0 rounded-[inherit] border border-b-0 border-[var(--border)]" />
            <div className="flex h-10.5 shrink-0 items-center justify-between px-4">
                <div className="flex items-center gap-2">
                    <div className={`${TODAY_SKELETON} size-5`} />
                    <div className={`${TODAY_SKELETON} h-4 w-20`} />
                </div>
                <div className={`${TODAY_SKELETON} size-6`} />
            </div>
            <TodayPaneSkeleton />
        </div>
    )
}
