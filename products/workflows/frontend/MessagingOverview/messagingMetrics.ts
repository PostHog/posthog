import type {
    MessagingCountsApi,
    MessagingOverviewKindEnumApi,
} from 'products/workflows/frontend/generated/api.schemas'

export const KIND_LABELS: Record<MessagingOverviewKindEnumApi, string> = {
    workflow: 'Workflow',
    broadcast: 'Broadcast',
    transactional: 'Transactional',
}

export function ratio(part: number, whole: number): number | null {
    return whole > 0 ? part / whole : null
}

export function sentCount(counts: MessagingCountsApi): number {
    return counts.email_sent + counts.push_sent
}

export function clickRate(counts: MessagingCountsApi): number | null {
    return ratio(counts.email_clicked, counts.email_delivered)
}
