// PROTOTYPE (throwaway): every message in the range, for the table's client-side facets. The overview endpoint
// pages 100 messages at a time, so this reads its pages once per range and keeps them, instead of sending the
// picked message ids back as a filter.
import { useValues } from 'kea'
import { useEffect, useState } from 'react'

import { teamLogic } from 'scenes/teamLogic'

import { hogFlowsMessagingOverviewRetrieve } from 'products/workflows/frontend/generated/api'
import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDateRange } from '../messagingOverviewLogic'

const PAGE = 100
const MAX_PAGES = 10
const cache: Record<string, MessagingMessageApi[]> = {}

export interface PrototypeMessages {
    messages: MessagingMessageApi[] | null
    failed: boolean
}

export function usePrototypeMessages(dateRange: MessagingDateRange): PrototypeMessages {
    const { currentTeamId } = useValues(teamLogic)
    const key = `${currentTeamId ?? ''}:${dateRange}`
    const [messages, setMessages] = useState<MessagingMessageApi[] | null>(cache[key] ?? null)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        if (!currentTeamId) {
            return
        }
        if (cache[key]) {
            setMessages(cache[key])
            return
        }
        let cancelled = false
        setFailed(false)
        const load = async (): Promise<MessagingMessageApi[]> => {
            const all: MessagingMessageApi[] = []
            for (let page = 0; page < MAX_PAGES; page++) {
                const response = await hogFlowsMessagingOverviewRetrieve(String(currentTeamId), {
                    date_from: dateRange,
                    tab: 'all',
                    limit: PAGE,
                    offset: page * PAGE,
                })
                all.push(...response.messages)
                if (all.length >= response.count || response.messages.length < PAGE) {
                    break
                }
            }
            return all
        }
        load()
            .then((all) => {
                cache[key] = all
                if (!cancelled) {
                    setMessages(all)
                }
            })
            .catch(() => !cancelled && setFailed(true))
        return () => {
            cancelled = true
        }
    }, [currentTeamId, key, dateRange])

    return { messages, failed }
}

/** Every lifecycle a message is in, for the `status:` facet. A paused message that also bounces is in both. */
export function messageStatuses(message: MessagingMessageApi): string[] {
    const statuses: string[] = []
    if (message.broadcast_state === 'failed') {
        statuses.push('failed')
    }
    if (message.needs_attention) {
        statuses.push('needs_attention')
    }
    if (message.paused) {
        statuses.push('paused')
    } else if (message.broadcast_state === 'scheduled') {
        statuses.push('scheduled')
    } else if (message.status === 'draft') {
        statuses.push('draft')
    } else if (
        message.status === 'active' &&
        (message.broadcast_state === null || message.broadcast_state === 'sending')
    ) {
        statuses.push('live')
    } else if (message.broadcast_state === 'sent' || message.broadcast_state === 'partially_sent') {
        statuses.push('sent')
    }
    return statuses
}

export const STATUS_LABELS: Record<string, string> = {
    live: 'Live',
    needs_attention: 'Needs attention',
    scheduled: 'Scheduled',
    paused: 'Paused',
    draft: 'Draft',
    failed: 'Failed',
    sent: 'Sent',
}
