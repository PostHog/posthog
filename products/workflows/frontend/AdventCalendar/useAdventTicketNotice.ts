import { useValues } from 'kea'
import { useCallback, useEffect, useRef, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'
const ANNOUNCED_MS = 5000

export interface AdventTicketAnchor {
    x: number
    top: number
    bottom: number
}

export interface AdventTicketLanding {
    day: number
    anchor: AdventTicketAnchor
}

export interface AdventTicketNotice {
    shown: AdventTicketLanding | null
    announcement: string
    onLanded: (landing: AdventTicketLanding) => void
    hide: () => void
}

function useNewAwards(): Record<number, boolean> {
    const { sendingTicketDay, serverTicketDays } = useValues(adventCalendarLogic)
    const isNew = useRef<Record<number, boolean>>({})
    useEffect(() => {
        if (sendingTicketDay !== null && !(sendingTicketDay in isNew.current)) {
            isNew.current[sendingTicketDay] = !serverTicketDays?.includes(sendingTicketDay)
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
    const [landing, setLanding] = useState<AdventTicketLanding | null>(null)
    const [shown, setShown] = useState<AdventTicketLanding | null>(null)

    useEffect(() => {
        if (!landing || sendingTicketDay === landing.day) {
            return
        }
        if (isLive && isNew[landing.day] && serverTicketDays?.includes(landing.day)) {
            setShown(landing)
            announce(landing.day)
        }
        setLanding(null)
    }, [landing, sendingTicketDay, serverTicketDays, isLive, isNew, announce])

    const hide = useCallback(() => setShown(null), [])
    return { shown, announcement, onLanded: setLanding, hide }
}
