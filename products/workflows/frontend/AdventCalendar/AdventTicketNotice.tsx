import './AdventCalendar.scss'

import { useValues } from 'kea'
import { useCallback, useLayoutEffect, useRef, useState } from 'react'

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

function clearOfCard(stage: Element, box: DOMRect, at: AdventPoint, notice: HTMLElement): number {
    const card = stage.querySelector(':scope > [data-attr="advent-door-card"]')?.getBoundingClientRect()
    const reach = notice.offsetHeight + RISE
    const half = notice.offsetWidth / 2
    if (
        !card ||
        card.bottom - box.top <= at.y - reach ||
        card.top - box.top >= at.y ||
        card.right - box.left <= at.x - half ||
        card.left - box.left >= at.x + half
    ) {
        return at.y
    }
    const above = card.top - box.top - EDGE_GAP
    const below = card.bottom - box.top + EDGE_GAP + reach
    return above >= reach ? above : below <= box.height ? below : at.y
}

function placementOf(anchor: AdventPoint | null, notice: HTMLElement, stage: Element): AdventPoint {
    const box = stage.getBoundingClientRect()
    const half = notice.offsetWidth / 2 + EDGE_GAP
    const at = anchor
        ? { x: Math.max(half, Math.min(anchor.x, box.width - half)), y: anchor.y }
        : { x: box.width / 2, y: box.height - EDGE_GAP }
    return { x: at.x, y: clearOfCard(stage, box, at, notice) }
}

function AdventTicketNoticeTag({ anchor }: { anchor: AdventPoint | null }): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const latest = useRef(anchor)
    latest.current = anchor
    const [placement, setPlacement] = useState<AdventPoint | null>(null)

    const place = useCallback((): void => {
        const notice = ref.current
        const stage = notice?.closest('.AdventFlowStage')
        if (notice && stage) {
            setPlacement(placementOf(latest.current, notice, stage))
        }
    }, [])

    useLayoutEffect(place, [place, anchor?.x, anchor?.y])

    useLayoutEffect(() => {
        const stage = ref.current?.closest('.AdventFlowStage')
        if (!stage) {
            return
        }
        const cards = new MutationObserver(place)
        cards.observe(stage, { childList: true })
        const size = new ResizeObserver(place)
        size.observe(stage)
        return () => {
            cards.disconnect()
            size.disconnect()
        }
    }, [place])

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
