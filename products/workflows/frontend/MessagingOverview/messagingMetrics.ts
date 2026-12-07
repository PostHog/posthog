import { ApiError } from 'lib/api-error'

import type {
    MessagingAttentionReasonEnumApi,
    MessagingBroadcastStateEnumApi,
    MessagingCountsApi,
    MessagingMessageApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

export function apiErrorStatus(error: unknown): number | null {
    return error instanceof ApiError && error.status ? error.status : null
}

export const KIND_LABELS: Record<MessagingOverviewKindEnumApi, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export const ATTENTION_REASON_LABELS: Record<MessagingAttentionReasonEnumApi, string> = {
    email_sending_paused: 'PostHog paused email for this message.',
    broadcast_failed: 'The broadcast failed to send.',
    bounce_rate_high: 'Too many emails bounce.',
    complaint_rate_high: 'Too many people mark the email as spam.',
    failure_rate_high: 'Too many sends fail.',
    workflow_email_paused: 'PostHog paused email for this workflow.',
}

const BROADCAST_STATUS_LABELS: Partial<Record<MessagingBroadcastStateEnumApi, string>> = {
    draft: 'Draft',
    scheduled: 'Scheduled',
    sending: 'Sending',
    partially_sent: 'Partly sent',
    failed: 'Failed',
    archived: 'Archived',
}

/** The status tags a row needs; none for a message that sends or has sent as planned. */
export function messageStatusLabels(
    message: Pick<MessagingMessageApi, 'paused' | 'email_sending_paused' | 'broadcast_state' | 'status'>
): string[] {
    const pausedBySender = message.status === 'draft' && message.paused && !message.email_sending_paused
    const lifecycle =
        pausedBySender && (!message.broadcast_state || message.broadcast_state === 'draft')
            ? 'Paused'
            : message.broadcast_state
              ? BROADCAST_STATUS_LABELS[message.broadcast_state]
              : message.status === 'draft'
                ? 'Draft'
                : message.status === 'archived'
                  ? 'Archived'
                  : undefined
    return [lifecycle, message.email_sending_paused ? 'Email paused' : undefined].filter(
        (label): label is string => !!label
    )
}

export function ratio(part: number, whole: number): number | null {
    return whole > 0 ? part / whole : null
}

export function sentCount(counts: MessagingCountsApi): number {
    return counts.email_sent + counts.push_sent
}

/** Emails that could record an open or a click. A send with tracking off can record neither, so it stays out of engagement rates. */
export function trackedEmailSends(counts: Pick<MessagingCountsApi, 'email_sent' | 'email_untracked'>): number {
    return Math.max(counts.email_sent - counts.email_untracked, 0)
}

export function openRate(
    counts: Pick<MessagingCountsApi, 'email_sent' | 'email_untracked' | 'email_opened' | 'push_opened' | 'push_sent'>
): number | null {
    return ratio(counts.email_opened + counts.push_opened, trackedEmailSends(counts) + counts.push_sent)
}

export function clickRate(
    counts: Pick<MessagingCountsApi, 'email_sent' | 'email_untracked' | 'email_clicked'>
): number | null {
    return ratio(counts.email_clicked, trackedEmailSends(counts))
}

export function bounceRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.email_bounced, counts.email_sent)
}

export function noDeviceRate(
    counts: Pick<MessagingCountsApi, 'push_sent' | 'push_skipped' | 'push_failed'>
): number | null {
    return ratio(counts.push_skipped, counts.push_sent + counts.push_skipped + counts.push_failed)
}

/** How loudly a message asks for attention: a failure or paused email is red, any other reason amber. */
export function messageTone(
    message: Pick<MessagingMessageApi, 'broadcast_state' | 'email_sending_paused' | 'attention_reasons'>
): 'danger' | 'warning' | null {
    if (message.broadcast_state === 'failed' || message.email_sending_paused) {
        return 'danger'
    }
    return message.attention_reasons.length > 0 ? 'warning' : null
}

export function attentionText(reasons: readonly MessagingAttentionReasonEnumApi[]): string {
    return reasons.map((reason) => ATTENTION_REASON_LABELS[reason]).join(' ')
}
