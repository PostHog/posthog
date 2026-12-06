// PROTOTYPE (throwaway): emails sent per sending domain in the last 7 days, counted from the real email log.
import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { dayjs } from 'lib/dayjs'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { projectLogic } from 'scenes/projectLogic'

import { transactionalEmailLogList } from 'products/messaging/frontend/generated/api'

const PAGE = 100
const MAX_PAGES = 5

export interface DomainVolumes {
    counts: Record<string, number>
    /** True when the log had more sends than were counted, so each count is a lower bound. */
    capped: boolean
}

export function useDomainVolumes(): DomainVolumes | null {
    const { currentProjectId } = useValues(projectLogic)
    const [volumes, setVolumes] = useState<DomainVolumes | null>(null)
    useEffect(() => {
        if (!currentProjectId) {
            return
        }
        let cancelled = false
        const load = async (): Promise<DomainVolumes> => {
            const counts: Record<string, number> = {}
            let capped = false
            for (let page = 0; page < MAX_PAGES; page++) {
                const response = await transactionalEmailLogList(String(currentProjectId), {
                    date_from: dayjs().subtract(7, 'day').toISOString(),
                    date_to: dayjs().toISOString(),
                    limit: PAGE,
                    offset: page * PAGE,
                })
                for (const entry of response.results) {
                    if (entry.sending_domain) {
                        counts[entry.sending_domain] = (counts[entry.sending_domain] ?? 0) + 1
                    }
                }
                capped = response.has_more
                if (!response.has_more) {
                    break
                }
            }
            return { counts, capped }
        }
        load()
            .then((result) => !cancelled && setVolumes(result))
            .catch(() => !cancelled && setVolumes({ counts: {}, capped: false }))
        return () => {
            cancelled = true
        }
    }, [currentProjectId])
    return volumes
}

export function formatVolume(volumes: DomainVolumes | null, domain: string): string | null {
    if (!volumes) {
        return null
    }
    const count = volumes.counts[domain] ?? 0
    return `${humanFriendlyNumber(count)}${volumes.capped && count ? '+' : ''}`
}
