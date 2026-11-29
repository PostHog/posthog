import { useActions, useValues } from 'kea'
import { useCallback, useEffect, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_LAST_DAY } from './adventContent'
import { AdventPoint } from './adventGraph'
import { AdventTicketFlight } from './AdventTicketFlight'
import { ADVENT_TICKET_NOTICE, AdventTicketNotice } from './AdventTicketNotice'
import { AdventFlowLayout, AdventFlowRect } from './flow/adventFlowLayout'
import { AdventFlowView } from './flow/AdventFlowStage'

interface Notice {
    key: number
    at: AdventPoint
}

const centerOf = ({ x, y, width, height }: AdventFlowRect): AdventPoint => ({ x: x + width / 2, y: y + height / 2 })
const topOf = ({ x, y, width }: AdventFlowRect): AdventPoint => ({ x: x + width / 2, y })

export function AdventRaffleOverlay({ view, layout }: { view: AdventFlowView; layout: AdventFlowLayout }): JSX.Element {
    const { ticketFlight, selectedDoorId, revealingDoor, ticketDays, isLive } = useValues(adventCalendarLogic)
    const { landTicket } = useActions(adventCalendarLogic)
    const [shownDay, setShownDay] = useState<number | null>(null)
    const [notice, setNotice] = useState<Notice | null>(null)
    const clearNotice = useCallback(() => setNotice(null), [])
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

    const isFlying = shownDay !== null && shownDay === flightDay && !!present && !!source
    const from = source ? view.toStage(centerOf(source.tile)) : null
    const land = (): void => {
        if (shownDay !== null && isLive && ticketDays.includes(shownDay) && source && present) {
            setNotice({ key: shownDay, at: view.toStage(topOf((isColumn ? source : present).tile)) })
        }
        landTicket()
    }

    return (
        <>
            {isFlying && from && present && (
                <AdventTicketFlight
                    key={shownDay}
                    from={{ x: from.x, y: Math.max(0, from.y) }}
                    to={isColumn ? { x: from.x, y: from.y + window.innerHeight } : view.toStage(centerOf(present.tile))}
                    onLand={land}
                />
            )}
            {notice && (
                <AdventTicketNotice
                    key={notice.key}
                    at={notice.at}
                    isCardShown={!!selectedDoorId && !revealingDoor}
                    onDone={clearNotice}
                />
            )}
            <span className="sr-only" role="status" data-attr="advent-ticket-live">
                {notice ? ADVENT_TICKET_NOTICE : ''}
            </span>
        </>
    )
}
