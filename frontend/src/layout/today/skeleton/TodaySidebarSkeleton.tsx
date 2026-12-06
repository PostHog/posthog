import '../TodayFrame.scss'

import { TodayPaneSkeleton } from './TodayPaneSkeleton'
import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

export function TodaySidebarSkeleton({ width }: { width: number }): JSX.Element {
    const phaseRef = useTodaySkeletonPhase()
    return (
        <div
            ref={phaseRef}
            data-quill
            aria-hidden
            className="TodayShell__sidebar TodayShell__sidebar--framed relative overflow-hidden bg-surface-primary"
            // eslint-disable-next-line react/forbid-dom-props
            style={{ width }}
        >
            <div className="flex h-10.5 shrink-0 items-center justify-between px-4">
                <div className="flex items-center gap-2">
                    <div className={`${TODAY_SKELETON} size-5`} />
                    <div className={`${TODAY_SKELETON} h-4 w-20`} />
                </div>
                <div className={`${TODAY_SKELETON} -me-2 size-7`} />
            </div>
            <TodayPaneSkeleton />
        </div>
    )
}
