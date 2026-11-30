import { CSSProperties } from 'react'

import { cn } from 'lib/utils/css-classes'

import { ADVENT_LAST_DAY } from './adventContent'
import { ADVENT_DOOR_SIZE, AdventDoor, adventDoorColorStyle } from './adventGraph'
import { AdventPresent } from './AdventPresent'
import { AdventRewardArt } from './AdventRewardArt'

export interface AdventDoorFaceProps {
    door: AdventDoor
    size: number
    zoom: number
    style?: CSSProperties
    tabIndex?: number
    onClick: () => void
}

export function AdventDoorFace({ door, size, zoom, style, tabIndex, onClick }: AdventDoorFaceProps): JSX.Element {
    return (
        <button
            type="button"
            className="AdventCard__face"
            style={{ ...style, width: size, height: size }}
            aria-label={`Door ${door.day}`}
            tabIndex={tabIndex}
            onClick={onClick}
        >
            {door.status === 'open' && door.reward ? (
                <AdventRewardArt reward={door.reward} className="size-full rounded-xl" fillsDoor />
            ) : door.day === ADVENT_LAST_DAY ? (
                <AdventPresent className="size-full" />
            ) : (
                <span
                    className={cn('AdventCard__door', door.status === 'locked' && 'AdventCard__door--locked')}
                    style={{
                        width: ADVENT_DOOR_SIZE,
                        height: ADVENT_DOOR_SIZE,
                        transform: `scale(${zoom})`,
                        ...adventDoorColorStyle(door),
                    }}
                >
                    {door.day}
                </span>
            )}
        </button>
    )
}
