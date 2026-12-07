import clsx from 'clsx'
import { useState } from 'react'

import { IconArrowLeft, IconArrowRight, IconCheckCircle, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTag, LemonTagType, Tooltip } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingAttentionReasonEnumApi,
    MessagingHealthStatusEnumApi,
    MessagingOverviewApi,
    MessagingSendingAllowanceApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { AddChannelButton } from '../AddChannelButton'
import { MessagingChannels } from '../MessagingChannels'
import { MessagingDeliverabilityBar } from '../MessagingDeliverabilityBar'
import { ATTENTION_REASON_LABELS, ratio } from '../messagingMetrics'

const PROJECT_REASON_LABELS: Record<MessagingAttentionReasonEnumApi, string> = {
    ...ATTENTION_REASON_LABELS,
    email_sending_paused: 'Email sending is paused for this project.',
    workflow_email_paused: 'PostHog paused email for at least one workflow.',
}

const STATUS_TAGS: Record<MessagingHealthStatusEnumApi, { label: string; type: LemonTagType }> = {
    healthy: { label: 'Healthy', type: 'success' },
    warning: { label: 'Needs attention', type: 'warning' },
    critical: { label: 'At risk', type: 'danger' },
    no_data: { label: 'No emails sent', type: 'muted' },
}

function RateTile({
    label,
    rate,
    limit,
    flagged = false,
    help,
}: {
    label: string
    rate: number | null
    limit: number | null
    flagged?: boolean
    help: string
}): JSX.Element {
    const atRisk = flagged && rate !== null && limit !== null && rate >= limit
    const nearRisk = flagged && !atRisk
    return (
        <Tooltip title={help}>
            <div className="flex min-w-0 flex-col gap-0.5 rounded-md bg-surface-secondary px-2.5 py-2">
                <span className="truncate text-xs text-secondary">{label}</span>
                <span
                    className={clsx(
                        'text-base font-semibold leading-tight tabular-nums',
                        atRisk ? 'text-danger' : nearRisk ? 'text-warning' : ''
                    )}
                >
                    {rate === null ? '-' : percentage(rate, 2)}
                </span>
                <span className="truncate text-xs text-tertiary">
                    {limit === null ? 'No hard limit' : `Limit ${percentage(limit, limit < 0.01 ? 2 : 1)}`}
                </span>
            </div>
        </Tooltip>
    )
}

function TierLimit({ allowance }: { allowance: MessagingSendingAllowanceApi }): JSX.Element {
    const sent = allowance.emails_sent_last_day
    const cap = allowance.emails_per_day
    if (cap === null) {
        return (
            <div
                className="flex flex-wrap items-baseline justify-between gap-x-2 text-xs"
                data-attr="messaging-hub-tier-limit"
            >
                <span className="font-medium">{`Sending tier ${allowance.tier}`}</span>
                <span className="tabular-nums text-secondary">{`${humanFriendlyNumber(sent)} emails in the last 24 hours`}</span>
            </div>
        )
    }
    const used = cap > 0 ? sent / cap : 0
    return (
        <div className="flex flex-col gap-1" data-attr="messaging-hub-tier-limit">
            <div className="flex flex-wrap items-baseline justify-between gap-x-2 text-xs">
                <span className="font-medium">{`Tier ${allowance.tier} daily email limit`}</span>
                <span className="tabular-nums text-secondary">
                    <span className="font-semibold text-primary">{humanFriendlyNumber(sent)}</span>
                    {` of ${humanFriendlyNumber(cap)} in the last 24 hours`}
                </span>
            </div>
            <LemonProgress
                percent={Math.max(used * 100, sent > 0 ? 1 : 0)}
                bgColor="var(--color-border-primary)"
                strokeColor={used >= 0.9 ? 'var(--danger)' : used >= 0.7 ? 'var(--warning)' : 'var(--brand-blue)'}
            />
        </div>
    )
}

function HealthFront({
    overview,
    onFlip,
    onInspect,
}: {
    overview: MessagingOverviewApi
    onFlip: () => void
    onInspect: () => void
}): JSX.Element {
    const { health, totals } = overview
    const status = STATUS_TAGS[health.status]
    const reasons = health.email_sending_paused
        ? health.status_reasons.filter((reason) => reason !== 'email_sending_paused')
        : health.status_reasons
    const reasonText = reasons.map((reason) => PROJECT_REASON_LABELS[reason]).join(' ')
    const delivered = ratio(totals.email_delivered, totals.email_sent)
    const pushOpened = ratio(totals.push_opened, totals.push_sent)

    return (
        <div className="flex flex-col gap-3 p-4">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Messaging health</h3>
                <Tooltip title={reasonText || undefined}>
                    <LemonTag
                        type={status.type}
                        size="small"
                        icon={health.status === 'healthy' ? <IconCheckCircle /> : <IconWarning />}
                    >
                        {status.label}
                    </LemonTag>
                </Tooltip>
                <div className="ml-auto flex items-center gap-1">
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={onFlip}
                        data-attr="messaging-hub-view-channels"
                    >
                        View channels
                    </LemonButton>
                    <AddChannelButton />
                </div>
            </div>
            {health.email_sending_paused && (
                <LemonBanner type="error">
                    Email sending is paused for this project. Contact support to resume it.
                </LemonBanner>
            )}
            {reasonText && (
                <p className="m-0 flex items-start gap-1.5 text-xs text-secondary">
                    <IconWarning className="mt-0.5 shrink-0 text-warning" />
                    <span>{reasonText}</span>
                </p>
            )}
            {health.sending_allowance && <TierLimit allowance={health.sending_allowance} />}
            <div className="grid grid-cols-3 gap-2" data-attr="messaging-hub-health-rates">
                <RateTile
                    label="Hard bounce rate"
                    rate={health.hard_bounce_rate}
                    limit={health.max_bounce_rate}
                    flagged={health.status_reasons.includes('bounce_rate_high')}
                    help={`Emails the recipient's server refused for good. Sending is at risk from ${percentage(health.max_bounce_rate, 1)}.`}
                />
                <RateTile
                    label="Spam complaint rate"
                    rate={health.complaint_rate}
                    limit={health.max_complaint_rate}
                    flagged={health.status_reasons.includes('complaint_rate_high')}
                    help={`Emails people marked as spam. Sending is at risk from ${percentage(health.max_complaint_rate, 2)}.`}
                />
                <RateTile
                    label="Failure rate"
                    rate={health.failure_rate}
                    limit={null}
                    help="Emails that could not be sent, for example because of a bad address."
                />
            </div>
            <div className="flex flex-col gap-2 border-t pt-3">
                <div className="flex items-end gap-5">
                    <div>
                        <div className="text-xs text-secondary">Email delivery</div>
                        <div className="text-xl font-semibold leading-tight tabular-nums">
                            {delivered === null ? '-' : percentage(delivered, 1)}
                        </div>
                    </div>
                    <div>
                        <div className="text-xs text-secondary">Push opens</div>
                        <div className="text-xl font-semibold leading-tight tabular-nums">
                            {pushOpened === null ? '-' : percentage(pushOpened, 1)}
                        </div>
                    </div>
                    <span className="mb-0.5 ml-auto text-right text-xs leading-snug text-tertiary">
                        Deliveries per email sent, opens per push sent
                    </span>
                </div>
                <MessagingDeliverabilityBar totals={totals} />
            </div>
            <LemonButton
                size="small"
                type="tertiary"
                sideIcon={<IconArrowRight />}
                onClick={onInspect}
                className="-mb-1 self-end"
                data-attr="messaging-hub-inspect-health"
            >
                Inspect health
            </LemonButton>
        </div>
    )
}

/** Health on the front and channels on the back. The channel checks start only when someone flips it. */
export function HealthCard({
    overview,
    onInspect,
}: {
    overview: MessagingOverviewApi
    onInspect: () => void
}): JSX.Element {
    const [flipped, setFlipped] = useState(false)
    return (
        <section
            className="relative min-w-0 [perspective:1800px]"
            data-attr="messaging-hub-health"
            data-flipped={flipped}
        >
            <div
                className="relative h-full transition-transform duration-700 ease-[cubic-bezier(.2,.7,.2,1)] [transform-style:preserve-3d] motion-reduce:transition-none"
                style={{ transform: flipped ? 'rotateY(180deg)' : 'rotateY(0deg)' }}
            >
                <div
                    className="h-full rounded-lg border bg-surface-primary [backface-visibility:hidden]"
                    aria-hidden={flipped}
                    {...(flipped ? { inert: '' } : {})}
                >
                    <HealthFront overview={overview} onFlip={() => setFlipped(true)} onInspect={onInspect} />
                </div>
                <div
                    className="absolute inset-0 overflow-y-auto rounded-lg border bg-surface-primary [backface-visibility:hidden]"
                    style={{ transform: 'rotateY(180deg)' }}
                    aria-hidden={!flipped}
                    {...(!flipped ? { inert: '' } : {})}
                    data-attr="messaging-hub-health-back"
                >
                    {flipped && (
                        <div className="flex flex-col gap-3 p-4">
                            <div className="flex items-center gap-2">
                                <LemonButton
                                    size="xsmall"
                                    type="tertiary"
                                    icon={<IconArrowLeft />}
                                    onClick={() => setFlipped(false)}
                                    data-attr="messaging-hub-back-to-health"
                                >
                                    Messaging health
                                </LemonButton>
                                <div className="ml-auto">
                                    <AddChannelButton />
                                </div>
                            </div>
                            <MessagingChannels />
                        </div>
                    )}
                </div>
            </div>
        </section>
    )
}
