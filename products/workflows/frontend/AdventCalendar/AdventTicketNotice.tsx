import './AdventCalendar.scss'

import { useValues } from 'kea'
import { useCallback, useLayoutEffect, useRef, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_LAST_DAY } from './adventContent'
import { AdventPoint } from './adventGraph'
import { AdventTicketIcon } from './AdventTicketIcon'
import { AdventNoticeBox, adventTicketNoticePlacement } from './adventTicketNoticePlacement'
import { ADVENT_TICKET_NOTICE_MS } from './adventTickets'
import { AdventFlowLayout } from './flow/adventFlowLayout'
import { AdventFlowView } from './flow/AdventFlowStage'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'

function presentAnchorOf(view: AdventFlowView, layout: AdventFlowLayout): AdventPoint | null {
    const present = layout.nodes.find((node) => node.door?.day === ADVENT_LAST_DAY)
    if (layout.orientation === 'column' || !present) {
        return null
    }
    return view.toStage({ x: present.tile.x + present.tile.width / 2, y: present.tile.y })
}

function cardOn(stage: Element, box: DOMRect): AdventNoticeBox | null {
    const card = stage.querySelector(':scope > [data-attr="advent-door-card"]')?.getBoundingClientRect()
    return card
        ? {
              left: card.left - box.left,
              top: card.top - box.top,
              right: card.right - box.left,
              bottom: card.bottom - box.top,
          }
        : null
}

function AdventTicketNoticeTag({ view, layout }: { view: AdventFlowView; layout: AdventFlowLayout }): JSX.Element {
    const ref = useRef<HTMLSpanElement>(null)
    const latest = useRef({ view, layout })
    latest.current = { view, layout }
    const [placement, setPlacement] = useState<AdventPoint | null>(null)

    const place = useCallback((): void => {
        const notice = ref.current
        const stage = notice?.closest('.AdventFlowStage')
        if (!notice || !stage) {
            return
        }
        const box = stage.getBoundingClientRect()
        const next = adventTicketNoticePlacement({
            stage: { width: box.width, height: box.height },
            notice: { width: notice.offsetWidth, height: notice.offsetHeight },
            present: presentAnchorOf(latest.current.view, latest.current.layout),
            card: cardOn(stage, box),
        })
        setPlacement((current) => (current?.x === next.x && current.y === next.y ? current : next))
    }, [])

    useLayoutEffect(place, [place, layout])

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
            {ticketNotice !== null && <AdventTicketNoticeTag key={ticketNotice} view={view} layout={layout} />}
            <span className="sr-only" role="status" data-attr="advent-ticket-live">
                {ticketNotice !== null && <span key={ticketNotice}>{ADVENT_TICKET_NOTICE}</span>}
            </span>
        </>
    )
}
