import { ReactNode } from 'react'

import { TodayBootLayout, bootThemeAttribute } from '../todayBootLayout'
import { TodayRailSkeleton } from './TodayRailSkeleton'
import { TodaySceneSkeleton } from './TodaySceneSkeleton'
import { TodaySidebarSkeleton } from './TodaySidebarSkeleton'
import { TodayTopBarSkeleton } from './TodayTopBarSkeleton'

export interface TodayAppSkeletonProps {
    layout: TodayBootLayout
    notice?: ReactNode
}

// Plain utilities only: the layout's own styles arrive with its lazy code.
export function TodayAppSkeleton({ layout, notice }: TodayAppSkeletonProps): JSX.Element {
    const sidebarShown = layout.sidebarWidth > 0
    return (
        <div
            data-quill
            role="status"
            aria-label="Loading PostHog"
            {...{ theme: bootThemeAttribute() }}
            className="flex h-dvh flex-col overflow-hidden bg-[var(--chrome)]"
        >
            <TodayTopBarSkeleton className="shrink-0" />
            <div className="flex min-h-0 flex-1">
                <TodayRailSkeleton tiles={layout.railTiles} footTile={layout.footTile} />
                {sidebarShown && <TodaySidebarSkeleton width={layout.sidebarWidth} className="shrink-0" />}
                <div
                    className={`relative min-w-0 flex-1 overflow-hidden bg-[var(--background)] p-4 ${
                        sidebarShown ? '' : 'rounded-tl-[var(--today-frame-radius,var(--radius))]'
                    }`}
                >
                    <div
                        className={`pointer-events-none absolute inset-0 rounded-[inherit] border-t border-[var(--border)] ${
                            sidebarShown ? '' : 'border-l'
                        }`}
                    />
                    {notice ? (
                        <div className="flex h-full flex-col items-center justify-center gap-3 text-center">
                            {notice}
                        </div>
                    ) : (
                        <TodaySceneSkeleton />
                    )}
                </div>
            </div>
        </div>
    )
}
