import './AdventCalendar.scss'

import { useValues } from 'kea'
import { useLayoutEffect, useRef, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_LAST_DAY } from './adventContent'
import { AdventPoint } from './adventGraph'
import { AdventTicketIcon } from './AdventTicketIcon'
import { ADVENT_TICKET_NOTICE_MS } from './adventTickets'
import { AdventFlowLayout } from './flow/adventFlowLayout'
import { AdventFlowView } from './flow/AdventFlowStage'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'
const EDGE_GAP = 8
const RISE = 40

function presentAnchorOf(view: AdventFlowView, layout: AdventFlowLayout): AdventPoint | null {
    const present = layout.nodes.find((node) => node.door?.day === ADVENT_LAST_DAY)
    if (layout.orientation === 'column' || !present) {
        return null
    }
    return view.toStage({ x: present.tile.x + present.tile.width / 2, y: present.tile.y })
}

function clearOfCard(stage: Element, stageTop: number, y: number, rise: number): number {
    const card = stage.querySelector(':scope > [data-attr="advent-door-card"]')?.getBoundingClientRect()
    if (!card || card.bottom - stageTop <= y - rise) {
        return y
    }
    const above = card.top - stageTop - EDGE_GAP
    return above >= rise ? above : y
}

function placementOf(anchor: AdventPoint | null, notice: HTMLElement, stage: Element): AdventPoint {
    const box = stage.getBoundingClientRect()
    if (!anchor) {
        return { x: box.width / 2, y: clearOfCard(stage, box.top, box.height - EDGE_GAP, notice.offsetHeight + RISE) }
    }
    const half = notice.offsetWidth / 2 + EDGE_GAP
    return { x: Math.max(half, Math.min(anchor.x, box.width - half)), y: anchor.y }
}

function AdventTicketNoticeTag({ anchor }: { anchor: AdventPoint | null }): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const latest = useRef(anchor)
    latest.current = anchor
    const [placement, setPlacement] = useState<AdventPoint | null>(null)

    useLayoutEffect(() => {
        const notice = ref.current
        const stage = notice?.closest('.AdventFlowStage')
        if (!notice || !stage) {
            return
        }
        const place = (): void => setPlacement(placementOf(latest.current, notice, stage))
        place()
        const observer = new MutationObserver(place)
        observer.observe(stage, { childList: true })
        return () => observer.disconnect()
    }, [])

    return (
        <span
            ref={ref}
            className="AdventTicketNotice"
            style={{ left: placement?.x, top: placement?.y, animationDuration: `${ADVENT_TICKET_NOTICE_MS}ms` }}
            data-attr="advent-ticket-notice"
            aria-hidden
        >
            <AdventTicketIcon className="h-3 w-5" />
            <span>{ADVENT_TICKET_NOTICE}</span>
        </span>
    )
}

export function AdventTicketNotice({ view, layout }: { view: AdventFlowView; layout: AdventFlowLayout }): JSX.Element {
    const { ticketNotice } = useValues(adventCalendarLogic)
    return (
        <>
            {ticketNotice !== null && (
                <AdventTicketNoticeTag key={ticketNotice} anchor={presentAnchorOf(view, layout)} />
            )}
            <span className="sr-only" role="status" data-attr="advent-ticket-live">
                {ticketNotice !== null && <span key={ticketNotice}>{ADVENT_TICKET_NOTICE}</span>}
            </span>
        </>
    )
}
