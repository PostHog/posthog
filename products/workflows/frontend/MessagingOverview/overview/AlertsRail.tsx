import clsx from 'clsx'
import { useActions, useValues } from 'kea'

import { IconArrowRight, IconCheckCircle, IconLetter, IconShield, IconWarning } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingAttentionReasonEnumApi,
    MessagingAttentionRowApi,
    MessagingHealthApi,
    MessagingOverviewApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { messagingDrawerLogic, peekForMessage } from '../drawer/messagingDrawerLogic'
import { HubSection } from '../hubUrl'
import { messagingChannelsLogic } from '../messagingChannelsLogic'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { attentionText } from '../messagingMetrics'
import { messagingOverviewLogic } from '../messagingOverviewLogic'

interface Alert {
    key: string
    tone: 'danger' | 'warning'
    icon: JSX.Element
    title: string
    /** Message names are customer content, so their rows stay out of recordings. */
    private?: boolean
    detail: string
    action: string
    onAction: () => void
}

const SHOWN = 6

function projectAlerts(
    health: MessagingHealthApi,
    unverifiedDomains: string[],
    goTo: (section: HubSection) => void
): Alert[] {
    const alerts: Alert[] = []
    if (health.email_sending_paused) {
        alerts.push({
            key: 'paused',
            tone: 'danger',
            icon: <IconShield className="text-lg text-danger" />,
            title: 'Email sending is paused',
            detail: 'No email leaves this project until support resumes it. Fix the open findings first.',
            action: 'See what to fix',
            onAction: () => goTo('health'),
        })
    }
    const rates: {
        key: string
        reason: MessagingAttentionReasonEnumApi
        label: string
        rate: number | null
        max: number
        digits: number
    }[] = [
        {
            key: 'bounce',
            reason: 'bounce_rate_high',
            label: 'Hard bounce rate',
            rate: health.hard_bounce_rate,
            max: health.max_bounce_rate,
            digits: 1,
        },
        {
            key: 'complaints',
            reason: 'complaint_rate_high',
            label: 'Spam complaints',
            rate: health.complaint_rate,
            max: health.max_complaint_rate,
            digits: 2,
        },
    ]
    for (const { key, reason, label, rate, max, digits } of rates) {
        if (rate !== null && health.status_reasons.includes(reason)) {
            alerts.push({
                key,
                tone: rate >= max ? 'danger' : 'warning',
                icon: <IconWarning className={clsx('text-lg', rate >= max ? 'text-danger' : 'text-warning')} />,
                title: `${label} at ${percentage(rate, 2)}`,
                detail: `Sending is at risk from ${percentage(max, digits)}.`,
                action: 'Inspect health',
                onAction: () => goTo('health'),
            })
        }
    }
    const allowance = health.sending_allowance
    if (allowance?.emails_per_day && allowance.emails_sent_last_day >= allowance.emails_per_day * 0.8) {
        alerts.push({
            key: 'allowance',
            tone: 'warning',
            icon: <IconWarning className="text-lg text-warning" />,
            title: "Near today's sending limit",
            detail: `${humanFriendlyNumber(allowance.emails_sent_last_day)} of ${humanFriendlyNumber(allowance.emails_per_day)} emails sent in the last 24 hours.`,
            action: 'See the warm-up',
            onAction: () => goTo('health'),
        })
    }
    for (const domain of unverifiedDomains) {
        alerts.push({
            key: `dns-${domain}`,
            tone: 'warning',
            icon: <IconLetter className="text-lg text-warning" />,
            title: `${domain} isn't verified`,
            private: true,
            detail: 'Email from this domain can fail until its DNS records are in place.',
            action: 'Check DNS',
            onAction: () => goTo('channels'),
        })
    }
    return alerts
}

function messageAlert(message: MessagingAttentionRowApi, onOpen: () => void): Alert {
    const failed = message.broadcast_state === 'failed'
    return {
        key: message.workflow_id,
        tone: failed || message.attention_reasons.includes('email_sending_paused') ? 'danger' : 'warning',
        icon: <MessagingKindIcon kind={message.kind} isCodeSend={message.is_code_send} size="small" />,
        title: message.name,
        private: true,
        detail:
            attentionText(message.attention_reasons) ||
            (failed ? 'The broadcast failed to send.' : 'Check this message.'),
        action: message.kind === 'broadcast' ? 'Open broadcast' : 'Open message',
        onAction: onOpen,
    }
}

/** What needs someone now: project limits from the overview, domains whose checks already ran, and the flagged messages. */
export function AlertsRail({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { domainStatuses } = useValues(messagingChannelsLogic)
    const { setSection } = useActions(messagingOverviewLogic)
    const { openPeek } = useActions(messagingDrawerLogic)

    const unverified = Object.entries(domainStatuses)
        .filter(([, status]) => status && !status.verified)
        .map(([domain]) => domain)
    const forProject = projectAlerts(overview.health, unverified, (section) => setSection(section))
    const alerts = [
        ...forProject,
        ...overview.attention.map((message) =>
            messageAlert(message, () => openPeek(peekForMessage(message), message.name))
        ),
    ]
    const shown = alerts.slice(0, SHOWN)
    // The overview lists only the first few flagged messages, so the count comes from the Needs attention tab.
    const total = forProject.length + (overview.tab_counts.needs_attention ?? overview.attention.length)

    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-alerts"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Needs attention</h3>
                {total > 0 && (
                    <LemonTag type="warning" size="small">
                        {humanFriendlyNumber(total)}
                    </LemonTag>
                )}
                {overview.attention.length > 0 && (
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        sideIcon={<IconArrowRight />}
                        className="ml-auto"
                        onClick={() => setSection('messages', null, 'needs_attention')}
                        data-attr="messaging-hub-alerts-see-all"
                    >
                        All in Messages
                    </LemonButton>
                )}
            </div>
            {shown.length === 0 ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 py-6 text-center text-secondary">
                    <IconCheckCircle className="text-3xl text-success" />
                    <span className="text-sm">Nothing needs you right now.</span>
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-1.5 p-0">
                    {shown.map((alert) => (
                        <li key={alert.key}>
                            <button
                                type="button"
                                className={clsx(
                                    'group/alert flex w-full cursor-pointer items-start gap-2.5 rounded-md border px-2.5 py-2 text-left transition-colors',
                                    alert.tone === 'danger'
                                        ? 'border-danger bg-danger-highlight'
                                        : 'border-warning bg-warning-highlight'
                                )}
                                onClick={alert.onAction}
                                data-attr="messaging-hub-alert"
                            >
                                <span className="mt-0.5 shrink-0">{alert.icon}</span>
                                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                                    <span
                                        className={clsx(
                                            'truncate text-sm font-semibold',
                                            alert.private && 'ph-no-capture'
                                        )}
                                        title={alert.title}
                                    >
                                        {alert.title}
                                    </span>
                                    <span className="line-clamp-2 text-xs text-secondary">{alert.detail}</span>
                                    <span className="flex items-center gap-1 text-xs font-semibold text-accent">
                                        {alert.action}
                                        <IconArrowRight className="transition-transform group-hover/alert:translate-x-0.5 motion-reduce:transition-none" />
                                    </span>
                                </span>
                            </button>
                        </li>
                    ))}
                    {total > shown.length && (
                        <li className="text-center text-xs text-tertiary">{`${humanFriendlyNumber(total - shown.length)} more`}</li>
                    )}
                </ul>
            )}
        </section>
    )
}
