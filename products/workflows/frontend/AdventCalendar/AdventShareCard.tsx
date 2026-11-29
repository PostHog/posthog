import './flow/AdventFlowStage.scss'
import './AdventShareCard.scss'

import { CSSProperties, forwardRef } from 'react'

import { cn } from 'lib/utils/css-classes'

import { ADVENT_LAST_DAY } from './adventContent'
import { AdventDoor, AdventGraph, adventDayColor, openDoors } from './adventGraph'
import { adventPaletteStyle } from './adventPalette'
import { AdventRewardArt } from './AdventRewardArt'
import { AdventShareAnswer } from './AdventShareAnswer'

const CARD_HEIGHT = 52.5
const PADDING = 3
const PLAQUE_HEIGHT = 12.4
const ANSWERS_WIDTH = 36
const DOOR_GAP = 1.2
const COLUMNS = 6
const ROWS = Math.ceil(ADVENT_LAST_DAY / COLUMNS)
const ANSWERS_HEIGHT = 40
const LARGEST_TEXT = 2.4
const LINES_PER_ANSWER = 2.7
const ANSWER_GAP = 0.8

function doorSize(hasAnswers: boolean): number {
    const width = 100 - 2 * PADDING - (hasAnswers ? ANSWERS_WIDTH + PADDING : 0)
    const height = CARD_HEIGHT - 2 * PADDING - PLAQUE_HEIGHT
    return Math.min((width - (COLUMNS - 1) * DOOR_GAP) / COLUMNS, (height - (ROWS - 1) * DOOR_GAP) / ROWS)
}

function answerText(count: number): number {
    return Math.min(LARGEST_TEXT, ANSWERS_HEIGHT / (count * LINES_PER_ANSWER + (count - 1) * ANSWER_GAP))
}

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

function ShareDoor({ door }: { door: AdventDoor }): JSX.Element {
    const reward = door.status === 'open' ? door.reward : undefined
    if (!reward) {
        const color = adventDayColor(door.day)
        return (
            <li
                className="AdventFlowStep__tile AdventShare__door"
                style={{ borderColor: color, color }}
                data-attr={`advent-door-${door.day}`}
            >
                {door.day}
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
    const style = {
        ...adventPaletteStyle(),
        '--advent-share-door': `${doorSize(answers.length > 0)}cqw`,
        '--advent-share-text': `${answerText(answers.length)}cqw`,
    } as CSSProperties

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
