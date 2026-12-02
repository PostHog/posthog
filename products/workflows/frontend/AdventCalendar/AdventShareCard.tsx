import './flow/AdventFlowStage.scss'
import './AdventShareCard.scss'

import { CSSProperties, forwardRef } from 'react'

import { cn } from 'lib/utils/css-classes'

import { ADVENT_LAST_DAY } from './adventContent'
import { AdventDoor, AdventGraph, adventDayColor, openDoors } from './adventGraph'
import { adventPaletteStyle } from './adventPalette'
import { AdventPresent } from './AdventPresent'
import { AdventRewardArt } from './AdventRewardArt'
import { AdventShareAnswer } from './AdventShareAnswer'

function doorPerDay(graph: AdventGraph): AdventDoor[] {
    const byDay = new Map<number, AdventDoor>()
    for (const door of graph.doors) {
        const kept = byDay.get(door.day)
        if (!kept || (kept.status !== 'open' && door.status === 'open')) {
            byDay.set(door.day, door)
        }
    }
    return [...byDay.values()].sort((a, b) => a.day - b.day)
}

const SHARE_DOOR_INK: Record<string, string> = {
    'var(--brand-red)': 'var(--color-red-600)',
    'var(--warning)': 'var(--color-yellow-700)',
}

function ShareDoor({ door }: { door: AdventDoor }): JSX.Element {
    const reward = door.status === 'open' ? door.reward : undefined
    if (!reward) {
        const color = adventDayColor(door.day)
        return (
            <li
                className="AdventShare__door"
                style={{ borderColor: color, color: SHARE_DOOR_INK[color] ?? color }}
                data-attr={`advent-door-${door.day}`}
            >
                {door.day === ADVENT_LAST_DAY ? (
                    <>
                        <AdventPresent className="AdventShare__present" />
                        <span className="sr-only">{door.day}</span>
                    </>
                ) : (
                    door.day
                )}
            </li>
        )
    }
    return (
        <li
            className={cn('AdventShare__hog', reward.isPortrait && 'AdventShare__hog--portrait')}
            data-attr={`advent-hog-${door.day}`}
        >
            <span className="AdventFlowPeek__window" />
            {reward.isPortrait ? (
                <img
                    src={reward.image.src}
                    alt={reward.name}
                    className="AdventShare__portrait"
                    decoding="async"
                    draggable={false}
                />
            ) : (
                <AdventRewardArt reward={reward} className="AdventShare__art" isTitled />
            )}
            <span className="AdventFlowPeek__shade" />
            <span className="AdventFlowPeek__frame" />
        </li>
    )
}

export interface AdventShareCardProps {
    graph: AdventGraph
    openCount: number
}

export const AdventShareCard = forwardRef<HTMLDivElement, AdventShareCardProps>(function AdventShareCard(
    { graph, openCount },
    ref
): JSX.Element {
    const answers = openDoors(graph).flatMap((door) =>
        door.question && door.answer ? [{ door, question: door.question, answer: door.answer }] : []
    )
    const doors = doorPerDay(graph)
    const style = { ...adventPaletteStyle(), '--advent-share-answers': answers.length } as CSSProperties

    return (
        <div ref={ref} className="AdventShare" style={style} data-attr="advent-share-card">
            <div className="AdventShare__sheet">
                <div className="AdventShare__main">
                    <div className="AdventShare__plaque">
                        <span className="AdventShare__eyebrow">{`${openCount} of ${ADVENT_LAST_DAY} doors open`}</span>
                        <span className="AdventShare__headline" translate="no">
                            A very merry PostHog
                        </span>
                        <span className="AdventShare__label">Made with PostHog Workflows</span>
                    </div>
                    <ul className="AdventShare__doors">
                        {doors.map((door) => (
                            <ShareDoor key={door.id} door={door} />
                        ))}
                    </ul>
                </div>
                {answers.length > 0 && (
                    <div className="AdventShare__answers">
                        <span className="AdventShare__answers-title">Your answers</span>
                        <ul className="AdventShare__answer-list">
                            {answers.map(({ door, question, answer }) => (
                                <AdventShareAnswer key={door.id} question={question} answer={answer} />
                            ))}
                        </ul>
                    </div>
                )}
                <span className="AdventShare__rule" />
            </div>
        </div>
    )
})
