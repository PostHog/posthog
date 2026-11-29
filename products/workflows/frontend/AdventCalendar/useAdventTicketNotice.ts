import { useValues } from 'kea'
import { useCallback, useEffect, useState } from 'react'

import { adventCalendarLogic } from './adventCalendarLogic'

export const ADVENT_TICKET_NOTICE = '1 ticket added to the raffle'
const ANNOUNCED_MS = 5000

export interface AdventTicketNotice {
    shownDay: number | null
    announcement: string
    onLanded: (day: number) => void
    hide: () => void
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
    const { earnedTicketDay, isLive } = useValues(adventCalendarLogic)
    const [announcement, announce] = useAnnouncement()
    const [landedDay, setLandedDay] = useState<number | null>(null)
    const [shownDay, setShownDay] = useState<number | null>(null)

    useEffect(() => {
        if (isLive && landedDay !== null && landedDay === earnedTicketDay) {
            setShownDay(landedDay)
            announce(landedDay)
        }
    }, [isLive, landedDay, earnedTicketDay, announce])

    const hide = useCallback(() => setShownDay(null), [])
    return { shownDay, announcement, onLanded: setLandedDay, hide }
}
