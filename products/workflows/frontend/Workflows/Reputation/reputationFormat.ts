import { percentage } from 'lib/utils/numbers'

export function formatRate(rate: number): string {
    return percentage(rate, 2, true)
}

export const FINDING_TYPE_LABELS: Record<string, string> = {
    DKIM: 'DKIM setup',
    DMARC: 'DMARC setup',
    SPF: 'SPF setup',
    BIMI: 'BIMI setup',
    COMPLAINT: 'Spam complaints',
    BOUNCE: 'Bounces',
    FEEDBACK_3P: 'Third-party feedback',
    IP_LISTING: 'Blocklist listing',
}

// Must match the endpoint's window (HogFlowViewSet.REPUTATION_WINDOW_DAYS) and cap
// (HogFlowViewSet.WORKFLOW_REPUTATION_LIMIT).
export const WINDOW_TOOLTIP = 'Calculated over your workflow email from the last 30 days.'
export const WORKFLOW_LIMIT = 50

// SES names providers as one capitalized word, which is not how people write most of them. Only
// the names that read wrong are listed; anything absent is shown as SES reports it, so a provider
// added to SES_ISP_DIMENSIONS still renders without a matching entry here. `__other__` is the
// backend's name for the volume it could not attribute to any of them.
const ISP_DISPLAY_NAMES: Record<string, string> = {
    Aol: 'AOL',
    Gmx: 'GMX',
    Icloud: 'Apple iCloud',
    MailRu: 'Mail.ru',
    __other__: 'Other providers',
}

export function ispDisplayName(isp: string): string {
    return ISP_DISPLAY_NAMES[isp] ?? isp
}
