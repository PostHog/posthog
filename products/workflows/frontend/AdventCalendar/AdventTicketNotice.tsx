import './AdventCalendar.scss'

import { AnimationEvent, useLayoutEffect, useRef, useState } from 'react'

import { AdventPoint } from './adventGraph'
import { AdventTicketIcon } from './AdventTicketIcon'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'
const EDGE_GAP = 8

const overlaps = (a: DOMRect, b: DOMRect): boolean =>
    a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom

export function AdventTicketNotice({
    at,
    isCardShown,
    onDone,
}: {
    at: AdventPoint
    isCardShown: boolean
    onDone: () => void
}): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const [x, setX] = useState(at.x)

    useLayoutEffect(() => {
        const notice = ref.current
        const stage = notice?.closest('.AdventFlowStage')
        if (!notice || !stage || !notice.offsetWidth || !stage.clientWidth) {
            return
        }
        const half = notice.offsetWidth / 2 + EDGE_GAP
        setX(Math.max(half, Math.min(at.x, stage.clientWidth - half)))
    }, [at.x])

    useLayoutEffect(() => {
        const notice = ref.current
        const stage = notice?.closest('.AdventFlowStage')
        if (!isCardShown || !notice || !stage) {
            return
        }
        const leaveCard = (): void => {
            const card = stage.querySelector('[data-attr="advent-door-card"]')
            if (card && overlaps(notice.getBoundingClientRect(), card.getBoundingClientRect())) {
                onDone()
            }
        }
        leaveCard()
        const observer = new MutationObserver(leaveCard)
        observer.observe(stage, { childList: true })
        return () => observer.disconnect()
    }, [isCardShown, onDone])

    const done = (event: AnimationEvent): void => {
        if (event.target === event.currentTarget) {
            onDone()
        }
    }

    return (
        <span
            ref={ref}
            className="AdventTicketNotice"
            style={{ left: x, top: at.y }}
            onAnimationEnd={done}
            data-attr="advent-ticket-notice"
            aria-hidden
        >
            <AdventTicketIcon className="h-3 w-5" />
            <span>{ADVENT_TICKET_NOTICE}</span>
        </span>
    )
}
