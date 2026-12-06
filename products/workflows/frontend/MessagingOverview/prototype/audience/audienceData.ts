// PROTOTYPE (throwaway): the Audience tab's data, read from real endpoints that exist today. People come from the
// persons API, subscription state from the opt-out and suppression lists, and each person's last email and
// engagement from the email log of the last 30 days. #110513's recipients endpoint would replace all of this.
import { useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { dayjs } from 'lib/dayjs'
import { useDebouncedValue } from 'lib/hooks/useDebouncedValue'
import { projectLogic } from 'scenes/projectLogic'

import {
    messagingPreferencesOptOutsRetrieve,
    messagingSuppressionsSuppressionsRetrieve,
    transactionalEmailLogList,
} from 'products/messaging/frontend/generated/api'
import type { TransactionalEmailLogEntryApi } from 'products/messaging/frontend/generated/api.schemas'
import { personsList } from 'products/persons/frontend/generated/api'
import type { PersonListRecordApi } from 'products/persons/frontend/generated/api.schemas'

export type Subscription = 'subscribed' | 'opted_out' | 'suppressed' | 'no_email'

export interface Recipient {
    uuid: string
    name: string
    email: string | null
    subscription: Subscription
    channels: ('email' | 'push')[]
    lastEmail: TransactionalEmailLogEntryApi | null
    sent: number
    opened: number
    clicked: number
}

export interface AudienceTotals {
    optedOut: number
    suppressed: number
    emailsSent: number
    opened: number
    clicked: number
    bounced: number
}

interface Lists {
    log: TransactionalEmailLogEntryApi[]
    optedOut: Set<string>
    optedOutCount: number
    suppressed: Set<string>
    suppressedCount: number
}

const listCache: Record<string, Lists> = {}

function useLists(projectId: string): Lists | null {
    const [lists, setLists] = useState<Lists | null>(listCache[projectId] ?? null)
    useEffect(() => {
        if (!projectId || listCache[projectId]) {
            return
        }
        let cancelled = false
        const range = { date_from: dayjs().subtract(30, 'day').toISOString(), date_to: dayjs().toISOString() }
        Promise.all([
            Promise.all(
                [0, 1, 2].map((page) =>
                    transactionalEmailLogList(projectId, { ...range, limit: 100, offset: page * 100 }).catch(() => ({
                        results: [],
                        has_more: false,
                    }))
                )
            ),
            messagingPreferencesOptOutsRetrieve(projectId, {}).catch(() => ({ count: 0, results: [] })),
            messagingSuppressionsSuppressionsRetrieve(projectId, {}).catch(() => ({ count: 0, results: [] })),
        ]).then(([pages, optOuts, suppressions]) => {
            listCache[projectId] = {
                log: pages.flatMap((page) => page.results),
                optedOut: new Set(optOuts.results.map((entry) => entry.identifier.toLowerCase())),
                optedOutCount: optOuts.count,
                suppressed: new Set(suppressions.results.map((entry) => entry.identifier.toLowerCase())),
                suppressedCount: suppressions.count,
            }
            if (!cancelled) {
                setLists(listCache[projectId])
            }
        })
        return () => {
            cancelled = true
        }
    }, [projectId])
    return lists
}

function propertiesOf(person: PersonListRecordApi): Record<string, unknown> {
    return (person.properties ?? {}) as Record<string, unknown>
}

function toRecipient(person: PersonListRecordApi, lists: Lists | null): Recipient {
    const properties = propertiesOf(person)
    const email = typeof properties.email === 'string' && properties.email ? properties.email : null
    const lowered = email?.toLowerCase() ?? ''
    const sends = email && lists ? lists.log.filter((entry) => entry.recipient.toLowerCase() === lowered) : []
    const os = String(properties.$os ?? '')
    const channels: Recipient['channels'] = []
    if (email && !lists?.suppressed.has(lowered)) {
        channels.push('email')
    }
    if (os === 'iOS' || os === 'Android') {
        channels.push('push')
    }
    return {
        uuid: person.uuid,
        name: person.name || email || person.distinct_ids[0] || 'Anonymous person',
        email,
        subscription: !email
            ? 'no_email'
            : lists?.suppressed.has(lowered)
              ? 'suppressed'
              : lists?.optedOut.has(lowered)
                ? 'opted_out'
                : 'subscribed',
        channels,
        lastEmail: sends[0] ?? null,
        sent: sends.length,
        opened: sends.filter((entry) => entry.opened).length,
        clicked: sends.filter((entry) => entry.clicked).length,
    }
}

export interface AudienceData {
    recipients: Recipient[] | null
    totalPeople: number | null
    totals: AudienceTotals | null
    failed: boolean
}

export function useAudienceData(search: string): AudienceData {
    const { currentProjectId } = useValues(projectLogic)
    const projectId = String(currentProjectId ?? '')
    const debounced = useDebouncedValue(search.trim(), 300)
    const lists = useLists(projectId)
    const [people, setPeople] = useState<PersonListRecordApi[] | null>(null)
    const [totalPeople, setTotalPeople] = useState<number | null>(null)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        if (!projectId) {
            return
        }
        let cancelled = false
        setFailed(false)
        personsList(projectId, { search: debounced || undefined, limit: 100 })
            .then((page) => {
                if (!cancelled) {
                    setPeople(page.results ?? [])
                    setTotalPeople(page.count ?? page.results?.length ?? 0)
                }
            })
            .catch(() => !cancelled && setFailed(true))
        return () => {
            cancelled = true
        }
    }, [projectId, debounced])

    const recipients = useMemo(() => {
        if (people === null) {
            return null
        }
        const fromPeople = people.map((person) => toRecipient(person, lists))
        // Sends to an address with no person record still reach someone, so they are listed too.
        const known = new Set(fromPeople.map((recipient) => recipient.email?.toLowerCase()).filter(Boolean))
        const needle = debounced.toLowerCase()
        const fromLog = new Map<string, Recipient>()
        for (const entry of lists?.log ?? []) {
            const email = entry.recipient.toLowerCase()
            if (known.has(email) || (needle && !email.includes(needle))) {
                continue
            }
            const recipient = fromLog.get(email) ?? {
                uuid: `log:${email}`,
                name: entry.recipient,
                email: entry.recipient,
                subscription: lists?.suppressed.has(email)
                    ? 'suppressed'
                    : lists?.optedOut.has(email)
                      ? 'opted_out'
                      : 'subscribed',
                channels: lists?.suppressed.has(email) ? [] : ['email'],
                lastEmail: entry,
                sent: 0,
                opened: 0,
                clicked: 0,
            }
            recipient.sent += 1
            recipient.opened += entry.opened ? 1 : 0
            recipient.clicked += entry.clicked ? 1 : 0
            fromLog.set(email, recipient)
        }
        return [...fromPeople, ...fromLog.values()]
    }, [people, lists, debounced])
    const totals = useMemo(
        (): AudienceTotals | null =>
            lists && {
                optedOut: lists.optedOutCount,
                suppressed: lists.suppressedCount,
                emailsSent: lists.log.length,
                opened: lists.log.filter((entry) => entry.opened).length,
                clicked: lists.log.filter((entry) => entry.clicked).length,
                bounced: lists.log.filter((entry) => entry.status === 'bounced').length,
            },
        [lists]
    )
    return {
        recipients,
        totalPeople:
            totalPeople === null || recipients === null ? totalPeople : Math.max(totalPeople, recipients.length),
        totals,
        failed,
    }
}
