import { Counter } from 'prom-client'

import { HogFunctionType } from '../../types'

export type EmailQueuePriorityClass = 'fast' | 'bulk'

export const EMAIL_QUEUE_PRIORITY: Record<EmailQueuePriorityClass, number> = {
    fast: 0,
    bulk: 1,
}

export function getEmailQueuePriorityClass(metadata: HogFunctionType['metadata']): EmailQueuePriorityClass {
    return metadata?.message_category_type === 'transactional' ? 'fast' : 'bulk'
}

export function getEmailQueuePriority(metadata: HogFunctionType['metadata']): number {
    return EMAIL_QUEUE_PRIORITY[getEmailQueuePriorityClass(metadata)]
}

export const cdpEmailQueuedTotal = new Counter({
    name: 'cdp_email_queued_total',
    help: 'Total emails routed to the dedicated email queue',
    labelNames: ['priority_class'] as const,
})
