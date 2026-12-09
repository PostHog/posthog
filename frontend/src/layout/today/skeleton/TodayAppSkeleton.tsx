import '../TodayFrame.scss'

import { CSSProperties, ReactNode } from 'react'

import { TodayBootLayout, bootThemeAttribute } from '../todayBootLayout'
import { TODAY_RAIL_WIDTH } from '../todayShellSizes'
import { TodaySceneSkeleton } from './TodaySceneSkeleton'
import { TodayShellSkeleton } from './TodayShellSkeleton'
import { TodayTopBarSkeleton } from './TodayTopBarSkeleton'

export interface TodayAppSkeletonProps {
    layout: TodayBootLayout
    notice?: ReactNode
}

// `.app-layout` loads with the lazy navigation styles, so the grid container sets its rules with utilities.
export function TodayAppSkeleton({ layout, notice }: TodayAppSkeletonProps): JSX.Element {
    const sidebarDocked = layout.sidebarWidth > 0
    return (
        <div
            role="status"
            aria-label="Loading PostHog"
            {...{ theme: bootThemeAttribute() }}
            className="TodayAppLayout TodayAppLayout--top-bar grid h-dvh overflow-hidden"
            // eslint-disable-next-line react/forbid-dom-props
            style={
                {
                    '--today-rail-width': `${TODAY_RAIL_WIDTH}px`,
                    '--left-nav-width': `${TODAY_RAIL_WIDTH + layout.sidebarWidth}px`,
                } as CSSProperties
            }
        >
            <TodayTopBarSkeleton className="TodayTopBar" />
            <TodayShellSkeleton
                railTiles={layout.railTiles}
                footTile={layout.footTile}
                sidebarWidth={layout.sidebarWidth}
            />
            <div aria-hidden className="TodayAppLayout__shadow" />
            <div data-quill aria-hidden className="TodayAppLayout__backdrop bg-[var(--chrome)]" />
            <div
                className={`TodayAppLayout__content relative overflow-hidden [grid-area:content] ${
                    sidebarDocked ? '' : 'TodayAppLayout__content--corner'
                }`}
            >
                <div data-quill aria-hidden className="TodayAppLayout__frame" />
                <div className="h-full bg-[var(--color-bg-primary)] p-4">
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
