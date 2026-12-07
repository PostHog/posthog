import { humanFriendlyNumber } from 'lib/utils/numbers'

import type {
    AwsTenantReputationApi,
    EmailSendingAllowanceApi,
    EmailSendingRatesApi,
    IspSendingHealthApi,
    WorkflowEmailSendingRatesApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { classifyRate, minimumVolumeToClassify } from './emailRateLevels'
import { FINDING_TYPE_LABELS, formatRate, ispDisplayName } from './reputationFormat'

export type ReputationSeverity = 'critical' | 'warning' | 'info'

/** Where an action sends the person to fix it. Every target is a real place or a real request. */
export type ReputationCta =
    | { kind: 'workflow'; workflowId: string; name: string; label: string }
    | { kind: 'channels'; label: string }
    | { kind: 'suppression'; label: string }
    | { kind: 'topics'; label: string }
    | { kind: 'tier_increase'; allowance: EmailSendingAllowanceApi; label: string }
    | { kind: 'support'; label: string }

export interface ReputationAction {
    id: string
    severity: ReputationSeverity
    title: string
    detail: string
    /** Workflow names are customer content, so the row stays out of recordings. */
    private?: boolean
    cta: ReputationCta | null
}

export interface ReputationContext {
    aws: AwsTenantReputationApi | null
    sendingSuspended: boolean
    reputation: EmailSendingRatesApi | null
    allowance: EmailSendingAllowanceApi | null
    workflows: readonly WorkflowEmailSendingRatesApi[]
    isps: readonly IspSendingHealthApi[]
    /** Sending domains whose DNS check ran and failed. Domains not checked yet are left out, not assumed broken. */
    unverifiedDomains: readonly string[]
    canRequestTierIncrease: boolean
}

export interface ReputationContextInput {
    aws?: AwsTenantReputationApi | null
    sendingSuspended?: boolean
    reputation?: EmailSendingRatesApi | null
    allowance?: EmailSendingAllowanceApi | null
    workflows?: readonly WorkflowEmailSendingRatesApi[]
    isps?: readonly IspSendingHealthApi[]
    domainStatuses?: Record<string, { verified: boolean } | null>
    canRequestTierIncrease?: boolean
}

export function buildReputationContext(input: ReputationContextInput): ReputationContext {
    return {
        aws: input.aws ?? null,
        sendingSuspended: !!input.sendingSuspended,
        reputation: input.reputation ?? null,
        allowance: input.allowance ?? null,
        workflows: input.workflows ?? [],
        isps: input.isps ?? [],
        unverifiedDomains: Object.entries(input.domainStatuses ?? {})
            .filter(([, status]) => status && !status.verified)
            .map(([domain]) => domain)
            .sort(),
        canRequestTierIncrease: !!input.canRequestTierIncrease,
    }
}

/** Near the allowance from this share of it, early enough to ask before sends start waiting. */
export const ALLOWANCE_WARNING_SHARE = 0.8
/** A provider accepting less than this share of mail is worth a look, when there's enough of it to judge. */
const ISP_DELIVERY_FLOOR = 0.9
const ISP_MIN_VOLUME = 100

const DNS_FINDINGS = new Set(['DKIM', 'DMARC', 'SPF', 'BIMI'])

function rateLevel(rate: number, volume: number, kind: 'bounce' | 'complaint'): 'healthy' | 'elevated' | 'high' {
    return volume < minimumVolumeToClassify(kind) ? 'healthy' : classifyRate(rate, kind)
}

function findingCta(findingType: string): ReputationCta | null {
    if (DNS_FINDINGS.has(findingType)) {
        return { kind: 'channels', label: 'Check DNS records' }
    }
    if (findingType === 'BOUNCE') {
        return { kind: 'suppression', label: 'View suppression list' }
    }
    if (findingType === 'COMPLAINT') {
        return { kind: 'topics', label: 'Review topics' }
    }
    return null
}

type Rule = (context: ReputationContext) => ReputationAction[]

/** Each rule reads the context and returns what someone should do. Order breaks ties within a severity. */
export const RULES: readonly Rule[] = [
    ({ aws, sendingSuspended }) =>
        aws?.sending_status === 'DISABLED' || sendingSuspended
            ? [
                  {
                      id: 'sending-paused',
                      severity: 'critical',
                      title: 'Email sending is paused',
                      detail: 'No email leaves this project until support resumes it. Fix the open findings first.',
                      cta: { kind: 'support', label: 'Contact support' },
                  },
              ]
            : [],
    ({ allowance }) => {
        const rates = allowance?.recent_rates
        if (!rates || (rates.bounces_within_limits && rates.complaints_within_limits)) {
            return []
        }
        const kind = rates.bounces_within_limits ? 'spam complaint' : 'bounce'
        return [
            {
                id: 'recent-rates-over-limit',
                severity: 'critical',
                title: `The ${kind} rate is over its limit`,
                detail: `Over the last ${rates.window_days} days. ${allowance.tier > 0 ? 'This can lower your daily allowance.' : 'This keeps your allowance from going up.'}`,
                cta: rates.bounces_within_limits
                    ? { kind: 'topics', label: 'Review topics' }
                    : { kind: 'suppression', label: 'View suppression list' },
            },
        ]
    },
    ({ aws }) =>
        (aws?.findings ?? []).map((finding, index) => ({
            id: `finding-${finding.finding_type}-${index}`,
            severity: finding.impact === 'HIGH' ? 'critical' : 'warning',
            title: FINDING_TYPE_LABELS[finding.finding_type] ?? finding.finding_type,
            detail: finding.description || 'Our email provider reported a problem with this project.',
            cta: findingCta(finding.finding_type),
        })),
    ({ workflows }) =>
        workflows
            .filter((workflow) => workflow.email_sending_paused)
            .map((workflow) => ({
                id: `workflow-paused-${workflow.hog_flow_id}`,
                severity: 'critical',
                title: `${workflow.hog_flow_name || 'A workflow'} stopped sending email`,
                detail: workflow.email_sending_paused_reason || 'Sending was paused for this workflow.',
                private: true,
                cta: {
                    kind: 'workflow',
                    workflowId: workflow.hog_flow_id,
                    name: workflow.hog_flow_name,
                    label: 'Open workflow',
                },
            })),
    ({ workflows }) =>
        workflows
            .filter((workflow) => !workflow.email_sending_paused)
            .flatMap((workflow): ReputationAction[] => {
                const bounce = rateLevel(workflow.bounce_rate, workflow.emails_sent, 'bounce')
                const complaint = rateLevel(workflow.complaint_rate, workflow.emails_sent, 'complaint')
                if (bounce !== 'high' && complaint !== 'high') {
                    return []
                }
                const what =
                    complaint === 'high'
                        ? `${formatRate(workflow.complaint_rate)} spam complaints`
                        : `${formatRate(workflow.bounce_rate)} bounces`
                return [
                    {
                        id: `workflow-rate-${workflow.hog_flow_id}`,
                        severity: 'warning',
                        title: `${workflow.hog_flow_name || 'A workflow'} has ${what}`,
                        detail: 'This workflow pulls the project rates up. Check its audience and content.',
                        private: true,
                        cta: {
                            kind: 'workflow',
                            workflowId: workflow.hog_flow_id,
                            name: workflow.hog_flow_name,
                            label: 'Open workflow',
                        },
                    },
                ]
            }),
    ({ reputation }) => {
        if (!reputation) {
            return []
        }
        const actions: ReputationAction[] = []
        const bounce = rateLevel(reputation.bounce_rate, reputation.emails_sent, 'bounce')
        if (bounce !== 'healthy') {
            actions.push({
                id: 'project-bounce-rate',
                severity: bounce === 'high' ? 'critical' : 'warning',
                title: `Bounce rate at ${formatRate(reputation.bounce_rate)}`,
                detail: 'Send to people who were active recently. Addresses that hard-bounce are suppressed for you.',
                cta: { kind: 'suppression', label: 'View suppression list' },
            })
        }
        const complaint = rateLevel(reputation.complaint_rate, reputation.emails_sent, 'complaint')
        if (complaint !== 'healthy') {
            actions.push({
                id: 'project-complaint-rate',
                severity: complaint === 'high' ? 'critical' : 'warning',
                title: `Spam complaints at ${formatRate(reputation.complaint_rate)}`,
                detail: 'Make it easy to unsubscribe, and only email people who asked to hear from you.',
                cta: { kind: 'topics', label: 'Review topics' },
            })
        }
        return actions
    },
    ({ allowance, canRequestTierIncrease }) => {
        if (
            !allowance?.enforced ||
            allowance.emails_sent_last_day < allowance.emails_per_day * ALLOWANCE_WARNING_SHARE
        ) {
            return []
        }
        const over = allowance.emails_sent_last_day >= allowance.emails_per_day
        return [
            {
                id: 'allowance',
                severity: over ? 'critical' : 'warning',
                title: over ? "Over today's sending allowance" : "Near today's sending allowance",
                detail: `${humanFriendlyNumber(allowance.emails_sent_last_day)} of ${humanFriendlyNumber(allowance.emails_per_day)} emails in the last 24 hours. Emails above it are sent later.`,
                cta:
                    canRequestTierIncrease && allowance.tier < allowance.max_tier
                        ? { kind: 'tier_increase', allowance, label: 'Request a higher allowance' }
                        : null,
            },
        ]
    },
    ({ unverifiedDomains }) =>
        unverifiedDomains.map((domain) => ({
            id: `domain-${domain}`,
            severity: 'warning',
            title: `${domain} isn't verified`,
            detail: 'Email from this domain can fail until its DNS records are in place.',
            private: true,
            cta: { kind: 'channels', label: 'Check DNS records' },
        })),
    ({ isps }) =>
        isps
            .filter(
                (isp) =>
                    isp.isp !== '__other__' &&
                    isp.emails_sent >= ISP_MIN_VOLUME &&
                    isp.delivery_rate !== null &&
                    isp.delivery_rate < ISP_DELIVERY_FLOOR
            )
            .map((isp) => ({
                id: `isp-${isp.isp}`,
                severity: 'info',
                title: `${ispDisplayName(isp.isp)} accepts ${formatRate(isp.delivery_rate ?? 0)} of your email`,
                detail: 'One provider turning mail away can hide behind healthy project rates. See the provider breakdown.',
                cta: null,
            })),
]

const SEVERITY_RANK: Record<ReputationSeverity, number> = { critical: 0, warning: 1, info: 2 }

/** Every action the rules find, most urgent first, rule order kept within a severity. */
export function reputationActions(context: ReputationContext): ReputationAction[] {
    const seen = new Set<string>()
    return RULES.flatMap((rule) => rule(context))
        .filter((action) => !seen.has(action.id) && seen.add(action.id))
        .map((action, index) => ({ action, index }))
        .sort((a, b) => SEVERITY_RANK[a.action.severity] - SEVERITY_RANK[b.action.severity] || a.index - b.index)
        .map(({ action }) => action)
}

export type ReputationStatus = 'paused' | 'at_risk' | 'watch' | 'healthy' | 'no_email'

/** One word for the whole project, from the most urgent action. */
export function reputationStatus(context: ReputationContext, actions: readonly ReputationAction[]): ReputationStatus {
    if (actions.some((action) => action.id === 'sending-paused')) {
        return 'paused'
    }
    if (actions.some((action) => action.severity === 'critical')) {
        return 'at_risk'
    }
    if (actions.some((action) => action.severity === 'warning')) {
        return 'watch'
    }
    return !context.reputation && context.workflows.length === 0 && context.isps.length === 0 ? 'no_email' : 'healthy'
}
