import {
    TODAY_RAIL_SHORT_ICON_CLASS,
    TODAY_RAIL_SHORT_PADDING_CLASS,
    TODAY_RAIL_SHORT_STACK_CLASS,
    TODAY_RAIL_SHORT_TILE_CLASS,
} from '../todayRailShort'
import { TODAY_RAIL_WIDTH } from '../todayShellSizes'
import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

export interface TodayRailSkeletonProps {
    tiles: number
    footTile: boolean
    className?: string
}

function RailTileSkeleton(): JSX.Element {
    return (
        <div className={`flex w-full shrink-0 flex-col items-center gap-1 ${TODAY_RAIL_SHORT_TILE_CLASS}`}>
            <div className={`${TODAY_SKELETON} size-10 ${TODAY_RAIL_SHORT_ICON_CLASS}`} />
            <div className="flex h-3 items-center">
                <div className={`${TODAY_SKELETON} h-2 w-8 rounded-sm`} />
            </div>
        </div>
    )
}

export function TodayRailSkeleton({ tiles, footTile, className = '' }: TodayRailSkeletonProps): JSX.Element {
    const phase = useTodaySkeletonPhase()
    return (
        <div
            data-quill
            aria-hidden
            className={`flex shrink-0 flex-col items-center gap-3 bg-[var(--chrome)] pt-3 pb-3 ${TODAY_RAIL_SHORT_STACK_CLASS} ${TODAY_RAIL_SHORT_PADDING_CLASS} ${className}`}
            // eslint-disable-next-line react/forbid-dom-props
            style={{ ...phase, width: TODAY_RAIL_WIDTH }}
        >
            <div
                className={`flex min-h-0 w-full flex-1 flex-col items-center gap-3 overflow-hidden ${TODAY_RAIL_SHORT_STACK_CLASS}`}
            >
                {Array.from({ length: tiles }, (_, index) => (
                    <RailTileSkeleton key={index} />
                ))}
            </div>
            {footTile && <RailTileSkeleton />}
            {/* More, then the account menu, which has no label. */}
            <RailTileSkeleton />
            <div className={`${TODAY_SKELETON} size-10 shrink-0`} />
        </div>
    )
}
