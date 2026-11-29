import { useValues } from 'kea'
import { useCallback, useEffect, useRef, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'
const ANNOUNCED_MS = 5000

export interface AdventTicketNotice {
    shownDay: number | null
    announcement: string
    onLanded: (day: number) => void
    hide: () => void
}

function useNewAwards(): Record<number, boolean> {
    const { sendingTicketDay, serverTicketDays } = useValues(adventCalendarLogic)
    const isNew = useRef<Record<number, boolean>>({})
    useEffect(() => {
        if (sendingTicketDay !== null && !(sendingTicketDay in isNew.current)) {
            isNew.current[sendingTicketDay] = !!serverTicketDays && !serverTicketDays.includes(sendingTicketDay)
        }
    }, [sendingTicketDay, serverTicketDays])
    return isNew.current
}

function useAnnouncement(): [string, (day: number) => void] {
    const [day, setDay] = useState<number | null>(null)
    useEffect(() => {
        if (day === null) {
            return
        }
        const timer = window.setTimeout(() => setDay(null), ANNOUNCED_MS)
        return () => window.clearTimeout(timer)
    }, [day])
    return [day === null ? '' : ADVENT_TICKET_NOTICE, setDay]
}

export function useAdventTicketNotice(): AdventTicketNotice {
    const { sendingTicketDay, serverTicketDays, isLive } = useValues(adventCalendarLogic)
    const isNew = useNewAwards()
    const [announcement, announce] = useAnnouncement()
    const [landedDay, setLandedDay] = useState<number | null>(null)
    const [shownDay, setShownDay] = useState<number | null>(null)

    useEffect(() => {
        if (landedDay === null || sendingTicketDay === landedDay) {
            return
        }
        if (isLive && isNew[landedDay] && serverTicketDays?.includes(landedDay)) {
            setShownDay(landedDay)
            announce(landedDay)
        }
        setLandedDay(null)
    }, [landedDay, sendingTicketDay, serverTicketDays, isLive, isNew, announce])

    const hide = useCallback(() => setShownDay(null), [])
    return { shownDay, announcement, onLanded: setLandedDay, hide }
}
