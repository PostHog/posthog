// PROTOTYPE (throwaway): the overview's "Needs attention" rail. Each alert has one action: a message opens in the
// drawer, a sending problem jumps to Health, and a domain without DNS jumps to Channels. Failing workflows follow
// the notice shape of #147133: what failed, why, and where to fix it.
import clsx from 'clsx'
import { useValues } from 'kea'

import { IconArrowRight, IconCheckCircle, IconLetter, IconShield, IconWarning } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingMessageApi, MessagingOverviewApi } from 'products/workflows/frontend/generated/api.schemas'

import { ATTENTION_REASON_LABELS } from '../messagingMetrics'
import { messagingOverviewLogic } from '../messagingOverviewLogic'
import { isDomainVerified } from './channels/domainChecks'
import { targetForMessage, useOpenMessage } from './OpenMessage'
import { PrototypeKindIcon } from './PrototypeKindIcon'
import { usePrototypeMessages } from './prototypeMessages'
import { setPrototypeParams } from './prototypeParams'

interface Alert {
    key: string
    tone: 'danger' | 'warning'
    icon: JSX.Element
    title: string
    detail: string
    action: string
    onAction: () => void
}

const SHOWN = 6

function messageAlert(message: MessagingMessageApi, open: ReturnType<typeof useOpenMessage>['open']): Alert {
    const failed = message.broadcast_state === 'failed'
    const reasons = message.attention_reasons.map((reason) => ATTENTION_REASON_LABELS[reason])
    return {
        key: message.workflow_id,
        tone: failed || message.email_sending_paused ? 'danger' : 'warning',
        icon: <PrototypeKindIcon kind={message.kind} isCodeSend={message.is_code_send} />,
        title: message.name,
        detail: (failed && !reasons.length ? ['The broadcast failed to send.'] : reasons).join(' '),
        action: message.kind === 'broadcast' ? 'Open broadcast' : 'Open workflow',
        onAction: () => open(targetForMessage(message)),
    }
}

function projectAlerts(overview: MessagingOverviewApi, unverifiedDomains: string[]): Alert[] {
    const alerts: Alert[] = []
    const goHealth = (): void => setPrototypeParams({ section: 'health', sub: '' }, { push: true })
    const { health } = overview
    if (health.email_sending_paused) {
        alerts.push({
            key: 'paused',
            tone: 'danger',
            icon: <IconShield className="text-lg text-danger" />,
            title: 'Email sending is paused',
            detail: 'No email leaves this project until support resumes it. Fix the open findings first.',
            action: 'See what to fix',
            onAction: goHealth,
        })
    }
    const bounce = health.hard_bounce_rate
    if (bounce !== null && bounce >= health.max_bounce_rate / 2) {
        alerts.push({
            key: 'bounce',
            tone: bounce >= health.max_bounce_rate ? 'danger' : 'warning',
            icon: <IconWarning className="text-lg text-warning" />,
            title: `Hard bounce rate at ${percentage(bounce, 2)}`,
            detail: `Sending is at risk from ${percentage(health.max_bounce_rate, 1)}. Clean the list before the next send.`,
            action: 'Inspect health',
            onAction: goHealth,
        })
    }
    const complaints = health.complaint_rate
    if (complaints !== null && complaints >= health.max_complaint_rate / 2) {
        alerts.push({
            key: 'complaints',
            tone: complaints >= health.max_complaint_rate ? 'danger' : 'warning',
            icon: <IconWarning className="text-lg text-warning" />,
            title: `Spam complaints at ${percentage(complaints, 2)}`,
            detail: `Sending is at risk from ${percentage(health.max_complaint_rate, 2)}.`,
            action: 'Inspect health',
            onAction: goHealth,
        })
    }
    const allowance = health.sending_allowance
    if (allowance?.emails_per_day && allowance.emails_sent_last_day >= allowance.emails_per_day * 0.8) {
        alerts.push({
            key: 'allowance',
            tone: 'warning',
            icon: <IconWarning className="text-lg text-warning" />,
            title: "Near today's sending limit",
            detail: `${humanFriendlyNumber(allowance.emails_sent_last_day)} of ${humanFriendlyNumber(allowance.emails_per_day)} emails sent. The rest wait for tomorrow.`,
            action: 'See the warm-up',
            onAction: goHealth,
        })
    }
    for (const domain of unverifiedDomains) {
        alerts.push({
            key: `dns-${domain}`,
            tone: 'warning',
            icon: <IconLetter className="text-lg text-warning" />,
            title: `${domain} needs DNS records`,
            detail: 'Email from this domain fails until SPF, DKIM and DMARC are in place.',
            action: 'Fix DNS',
            onAction: () => setPrototypeParams({ section: 'channels', sub: '' }, { push: true }),
        })
    }
    return alerts
}

export function AlertsRail({
    overview,
    className,
}: {
    overview: MessagingOverviewApi
    className?: string
}): JSX.Element {
    const { params } = useValues(messagingOverviewLogic)
    const { messages } = usePrototypeMessages(params.dateRange)
    const { domainGroupedEmailIntegrations } = useValues(integrationsLogic)
    const { open } = useOpenMessage()

    const unverified = domainGroupedEmailIntegrations.filter((group) => !isDomainVerified(group)).map((g) => g.domain)
    const attention = (messages ?? overview.messages)
        .filter((message) => message.needs_attention || message.broadcast_state === 'failed')
        .sort((a, b) => Number(b.broadcast_state === 'failed') - Number(a.broadcast_state === 'failed'))
    const alerts = [...projectAlerts(overview, unverified), ...attention.map((message) => messageAlert(message, open))]
    const shown = alerts.slice(0, SHOWN)

    return (
        <section
            className={clsx('flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4', className)}
            data-attr="prototype-alerts"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-base font-semibold">Needs attention</h3>
                {alerts.length > 0 && (
                    <LemonTag type="warning" size="small">
                        {alerts.length}
                    </LemonTag>
                )}
                {attention.length > 0 && (
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        sideIcon={<IconArrowRight />}
                        className="ml-auto"
                        onClick={() =>
                            setPrototypeParams(
                                {
                                    section: 'messages',
                                    mview: 'needs-attention',
                                    mq: 'status:needs_attention',
                                    ms: '',
                                },
                                { push: true }
                            )
                        }
                        data-attr="prototype-alerts-see-all"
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
                                        ? 'border-danger/30 bg-danger-highlight/40 hover:bg-danger-highlight'
                                        : 'border-warning/30 bg-warning-highlight/30 hover:bg-warning-highlight'
                                )}
                                onClick={alert.onAction}
                                data-attr="prototype-alert"
                            >
                                <span className="mt-0.5 shrink-0">{alert.icon}</span>
                                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                                    <span className="truncate text-sm font-semibold" title={alert.title}>
                                        {alert.title}
                                    </span>
                                    <span className="line-clamp-2 text-xs text-secondary">{alert.detail}</span>
                                    <span className="flex items-center gap-1 text-xs font-semibold text-accent">
                                        {alert.action}
                                        <IconArrowRight className="transition-transform group-hover/alert:translate-x-0.5" />
                                    </span>
                                </span>
                            </button>
                        </li>
                    ))}
                    {alerts.length > SHOWN && (
                        <li className="text-center text-xs text-tertiary">{`${alerts.length - SHOWN} more`}</li>
                    )}
                </ul>
            )}
        </section>
    )
}
