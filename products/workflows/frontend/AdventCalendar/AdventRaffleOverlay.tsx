import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_LAST_DAY } from './adventContent'
import { AdventPoint } from './adventGraph'
import { AdventTicketFlight } from './AdventTicketFlight'
import { AdventFlowLayout, AdventFlowNode, AdventFlowRect } from './flow/adventFlowLayout'
import { AdventFlowView } from './flow/AdventFlowStage'

interface FlightPath {
    from: AdventPoint
    to: AdventPoint
}

const centerOf = ({ x, y, width, height }: AdventFlowRect): AdventPoint => ({ x: x + width / 2, y: y + height / 2 })

function flightPathOf(
    view: AdventFlowView,
    isColumn: boolean,
    source: AdventFlowNode,
    present: AdventFlowNode
): FlightPath {
    const from = view.toStage(centerOf(source.tile))
    const to = isColumn
        ? { x: from.x, y: Math.max(0, from.y) + window.innerHeight }
        : view.toStage(centerOf(present.tile))
    return { from: { x: from.x, y: Math.max(0, from.y) }, to }
}

export function AdventRaffleOverlay({
    view,
    layout,
}: {
    view: AdventFlowView
    layout: AdventFlowLayout
}): JSX.Element | null {
    const { ticketFlight, selectedDoorId } = useValues(adventCalendarLogic)
    const { landTicket } = useActions(adventCalendarLogic)
    const [shownDay, setShownDay] = useState<number | null>(null)
    const isColumn = layout.orientation === 'column'
    const present = layout.nodes.find((node) => node.door?.day === ADVENT_LAST_DAY)
    const source = layout.nodes.find((node) => node.door?.day === ticketFlight && node.door.status === 'open')
    const isHeldByCard = isColumn && !!selectedDoorId
    const presentId = present?.id ?? null
    const flightDay = !isHeldByCard && presentId ? ticketFlight : null

    useEffect(() => {
        if (flightDay === null || presentId === null) {
            setShownDay(null)
            return
        }
        const frame = requestAnimationFrame(() => setShownDay(flightDay))
        return () => cancelAnimationFrame(frame)
    }, [flightDay, presentId])

    if (shownDay === null || shownDay !== flightDay || !present || !source) {
        return null
    }
    const path = flightPathOf(view, isColumn, source, present)
    return <AdventTicketFlight key={shownDay} from={path.from} to={path.to} onLand={() => landTicket(shownDay)} />
}
