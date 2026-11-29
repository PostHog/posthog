import './AdventCalendar.scss'

import { AnimationEvent, useLayoutEffect, useRef, useState } from 'react'

import { AdventTicketIcon } from './AdventTicketIcon'
import { ADVENT_TICKET_NOTICE } from './useAdventTicketNotice'

const EDGE_GAP = 8
const RISE = 40

export interface AdventTicketAnchor {
    x: number
    top: number
    bottom: number
}

interface Placement {
    x: number
    y: number
}

function placementOf(anchor: AdventTicketAnchor, notice: HTMLElement): Placement | null {
    const stageWidth = notice.closest('.AdventFlowStage')?.clientWidth
    if (!stageWidth || !notice.offsetWidth) {
        return null
    }
    const half = notice.offsetWidth / 2 + EDGE_GAP
    const x = Math.max(half, Math.min(anchor.x, stageWidth - half))
    const hasRoomAbove = anchor.top >= notice.offsetHeight + RISE + EDGE_GAP
    return { x, y: hasRoomAbove ? anchor.top : anchor.bottom + notice.offsetHeight + RISE }
}

export function AdventTicketNotice({
    anchor,
    onDone,
}: {
    anchor: AdventTicketAnchor
    onDone: () => void
}): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const { x, top, bottom } = anchor
    const [placement, setPlacement] = useState<Placement>({ x, y: top })

    useLayoutEffect(() => {
        const measured = ref.current && placementOf({ x, top, bottom }, ref.current)
        if (measured) {
            setPlacement(measured)
        }
    }, [x, top, bottom])

    const done = (event: AnimationEvent): void => {
        if (event.target === event.currentTarget) {
            onDone()
        }
    }

    return (
        <span
            ref={ref}
            className="AdventTicketNotice"
            style={{ left: placement.x, top: placement.y }}
            onAnimationEnd={done}
            data-attr="advent-ticket-notice"
            aria-hidden
        >
            <AdventTicketIcon className="h-3 w-5" />
            <span>{ADVENT_TICKET_NOTICE}</span>
        </span>
    )
}
