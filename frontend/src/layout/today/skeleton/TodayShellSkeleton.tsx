import '../TodayFrame.scss'

import { TodayRailSkeleton } from './TodayRailSkeleton'
import { TodaySidebarSkeleton } from './TodaySidebarSkeleton'

export interface TodayShellSkeletonProps {
    railTiles: number
    footTile: boolean
    /** The docked sidebar's width, or 0 when no sidebar is docked. */
    sidebarWidth: number
}

export function TodayShellSkeleton({ railTiles, footTile, sidebarWidth }: TodayShellSkeletonProps): JSX.Element {
    return (
        <div className="TodayShell">
            <TodayRailSkeleton className="TodayShell__rail" tiles={railTiles} footTile={footTile} />
            {sidebarWidth > 0 && <TodaySidebarSkeleton width={sidebarWidth} />}
        </div>
    )
}
