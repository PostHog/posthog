import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_LAST_DAY } from './adventContent'
import { AdventPoint } from './adventGraph'
import { AdventTicketFlight } from './AdventTicketFlight'
import { AdventTicketNotice } from './AdventTicketNotice'
import { AdventFlowLayout, AdventFlowNode, AdventFlowRect } from './flow/adventFlowLayout'
import { AdventFlowView } from './flow/AdventFlowStage'
import { AdventTicketAnchor, useAdventTicketNotice } from './useAdventTicketNotice'

interface FlightPath {
    from: AdventPoint
    to: AdventPoint
}

const centerOf = ({ x, y, width, height }: AdventFlowRect): AdventPoint => ({ x: x + width / 2, y: y + height / 2 })

function anchorOf(view: AdventFlowView, { x, y, width, height }: AdventFlowRect): AdventTicketAnchor {
    const top = view.toStage({ x: x + width / 2, y })
    return { x: top.x, top: top.y, bottom: view.toStage({ x, y: y + height }).y }
}

function flightPathOf(
    view: AdventFlowView,
    isColumn: boolean,
    source: AdventFlowNode,
    present: AdventFlowNode
): FlightPath {
    const from = view.toStage(centerOf(source.tile))
    const to = isColumn ? { x: from.x, y: from.y + window.innerHeight } : view.toStage(centerOf(present.tile))
    return { from: { x: from.x, y: Math.max(0, from.y) }, to }
}

export function AdventRaffleOverlay({ view, layout }: { view: AdventFlowView; layout: AdventFlowLayout }): JSX.Element {
    const { ticketFlight, selectedDoorId } = useValues(adventCalendarLogic)
    const { landTicket } = useActions(adventCalendarLogic)
    const notice = useAdventTicketNotice()
    const [shownDay, setShownDay] = useState<number | null>(null)
    const isColumn = layout.orientation === 'column'
    const present = layout.nodes.find((node) => node.door?.day === ADVENT_LAST_DAY)
    const source = layout.nodes.find((node) => node.door?.day === ticketFlight && node.door.status === 'open')
    const isHeldByCard = isColumn && !!selectedDoorId
    const presentId = present?.id
    const flightDay = !isHeldByCard && presentId ? ticketFlight : null

    useEffect(() => {
        if (flightDay === null || presentId === undefined) {
            setShownDay(null)
            return
        }
        const frame = requestAnimationFrame(() => setShownDay(flightDay))
        return () => cancelAnimationFrame(frame)
    }, [flightDay, presentId])

    const isFlying = shownDay !== null && shownDay === flightDay
    const path = isFlying && source && present ? flightPathOf(view, isColumn, source, present) : null
    const land = (): void => {
        const anchorNode = isColumn ? source : present
        if (shownDay !== null && anchorNode) {
            notice.onLanded({ day: shownDay, anchor: anchorOf(view, anchorNode.tile) })
        }
        landTicket()
    }

    return (
        <>
            {path && <AdventTicketFlight key={shownDay} from={path.from} to={path.to} onLand={land} />}
            {notice.shown && (
                <AdventTicketNotice key={notice.shown.day} anchor={notice.shown.anchor} onDone={notice.hide} />
            )}
            <span className="sr-only" role="status" data-attr="advent-ticket-live">
                {notice.announcement}
            </span>
        </>
    )
}
