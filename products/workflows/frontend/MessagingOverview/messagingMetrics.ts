import { urls } from 'scenes/urls'

import type {
    MessagingAttentionReasonEnumApi,
    MessagingCountsApi,
    MessagingMessageApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

export const KIND_LABELS: Record<MessagingOverviewKindEnumApi, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export const ATTENTION_REASON_LABELS: Record<MessagingAttentionReasonEnumApi, string> = {
    email_sending_paused: 'Email sending is paused for this project.',
    broadcast_failed: 'The broadcast failed to send.',
    bounce_rate_high: 'Too many emails bounce.',
    complaint_rate_high: 'Too many people mark the email as spam.',
    failure_rate_high: 'Too many sends fail.',
    workflow_email_paused: 'PostHog paused email for this workflow.',
}

export function ratio(part: number, whole: number): number | null {
    return whole > 0 ? part / whole : null
}

export function sentCount(counts: MessagingCountsApi): number {
    return counts.email_sent + counts.push_sent
}

export function openRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.email_opened + counts.push_opened, counts.email_delivered + counts.push_sent)
}

export function clickRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.email_clicked, counts.email_delivered)
}

export function bounceRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.email_bounced, counts.email_sent)
}

export function noDeviceRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.push_skipped, counts.push_sent + counts.push_skipped + counts.push_failed)
}

export function messageEditorHref(message: MessagingMessageApi): string {
    if (message.kind === 'broadcast') {
        return urls.broadcast(message.workflow_id)
    }
    if (message.is_code_send && message.code_email_id) {
        return urls.transactionalCodeEmail(message.code_email_id)
    }
    if (message.kind === 'transactional' && message.template_id) {
        return urls.transactionalTemplate(message.template_id)
    }
    return urls.workflow(message.workflow_id, 'workflow')
}
