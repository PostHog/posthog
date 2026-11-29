import './AdventPictureCast.scss'

import { CSSProperties } from 'react'

import { adventDoorGround, AdventGraph, adventHogSize, adventPictureAt, openDoors } from './adventGraph'
import { AdventRewardArt } from './AdventRewardArt'

export interface AdventPictureCastProps {
    graph: AdventGraph
}

export function AdventPictureCast({ graph }: AdventPictureCastProps): JSX.Element {
    const hogs = openDoors(graph).flatMap((door) => (door.reward ? [{ door, reward: door.reward }] : []))

    return (
        <>
            {hogs.map(({ door, reward }) => {
                const ground = adventDoorGround(door)
                const size = { '--advent-hog-size': `${adventHogSize(door) / 12}cqw` } as CSSProperties
                return (
                    <span
                        key={door.id}
                        className="AdventPicture__spot"
                        style={{ ...adventPictureAt(ground), zIndex: Math.round(ground.y) }}
                    >
                        <span data-attr={`advent-hog-${door.day}`} className="AdventPicture__hog" style={size}>
                            <span className="AdventPicture__shadow" />
                            <AdventRewardArt reward={reward} className="relative size-full" isTitled />
                        </span>
                        {door.question && door.answer && (
                            <span className="AdventPicture__pick" data-attr="advent-door-pick">
                                <span className="AdventPicture__pick-topic">{door.question.topic}</span>
                                <span className="AdventPicture__pick-answer">{door.answer.label}</span>
                            </span>
                        )}
                    </span>
                )
            })}
        </>
    )
}
