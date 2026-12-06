// PROTOTYPE (throwaway): Messaging health, with Delivery folded in. "View channels" flips the card in 3D to the
// real channel list, "+ Add channel" opens channel setup directly, and the title or "Inspect health" opens the
// full Reputation view, so none of its detail is lost.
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
} from 'products/workflows/frontend/generated/api.schemas'

import { MessagingChannels } from '../MessagingChannels'
import { MessagingDeliverabilityBar } from '../MessagingDeliverabilityBar'
import { ATTENTION_REASON_LABELS, ratio } from '../messagingMetrics'
import { AddChannelButton } from './AddChannelButton'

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
    help,
}: {
    label: string
    rate: number | null
    limit: number | null
    help: string
}): JSX.Element {
    const atRisk = rate !== null && limit !== null && rate >= limit
    const nearRisk = rate !== null && limit !== null && !atRisk && rate >= limit / 2
    return (
        <Tooltip title={help}>
            <div className="flex min-w-0 flex-col gap-0.5 rounded-md bg-surface-secondary px-2.5 py-2" tabIndex={0}>
                <span className="truncate text-[11px] text-secondary">{label}</span>
                <span
                    className={clsx(
                        'text-base font-semibold leading-tight tabular-nums',
                        atRisk ? 'text-danger' : nearRisk ? 'text-warning' : ''
                    )}
                >
                    {rate === null ? '-' : percentage(rate, 2)}
                </span>
                <span className="truncate text-[10px] text-tertiary">
                    {limit === null ? 'No hard limit' : `Limit ${percentage(limit, limit < 0.01 ? 2 : 1)}`}
                </span>
            </div>
        </Tooltip>
    )
}

function TierLimit({ overview }: { overview: MessagingOverviewApi }): JSX.Element | null {
    const allowance = overview.health.sending_allowance
    if (!allowance) {
        return null
    }
    const sent = allowance.emails_sent_last_day
    const cap = allowance.emails_per_day
    const used = cap ? sent / cap : 0
    return (
        <div className="flex flex-col gap-1" data-attr="prototype-tier-limit">
            <div className="flex flex-wrap items-baseline justify-between gap-x-2 text-xs">
                <span className="font-medium">{`Tier ${allowance.tier} daily email limit`}</span>
                <span className="tabular-nums text-secondary">
                    {cap === null ? (
                        <Tooltip title="Daily caps are not enforced for this project yet, so every send goes out.">
                            <span className="cursor-help underline decoration-dotted">{`${humanFriendlyNumber(sent)} sent · not enforced`}</span>
                        </Tooltip>
                    ) : (
                        <>
                            <span className="font-semibold text-primary">{humanFriendlyNumber(sent)}</span>
                            {` of ${humanFriendlyNumber(cap)} in the last 24 hours`}
                        </>
                    )}
                </span>
            </div>
            <LemonProgress
                percent={cap === null ? 0 : Math.max(used * 100, sent > 0 ? 1 : 0)}
                bgColor="var(--color-border-primary)"
                strokeColor={
                    used >= 0.9
                        ? 'var(--danger)'
                        : used >= 0.7
                          ? 'var(--warning)'
                          : 'var(--color-accent, var(--brand-blue))'
                }
                className={cap === null ? 'opacity-60' : undefined}
            />
            {cap !== null && (
                <span className="text-[10px] text-tertiary">{`${humanFriendlyNumber(Math.max(0, cap - sent))} left today`}</span>
            )}
        </div>
    )
}

function Delivery({ overview, wide }: { overview: MessagingOverviewApi; wide?: boolean }): JSX.Element {
    const { totals } = overview
    const delivered = ratio(totals.email_delivered, totals.email_sent)
    const pushOpened = ratio(totals.push_opened, totals.push_sent)
    return (
        <div className={clsx('flex flex-col gap-2', !wide && 'border-t pt-3')} data-attr="prototype-health-delivery">
            <div className="flex items-end gap-5">
                <div>
                    <div className="text-[11px] text-secondary">Email delivery</div>
                    <div className="text-xl font-semibold leading-tight tabular-nums">
                        {delivered === null ? '-' : percentage(delivered, 1)}
                    </div>
                </div>
                <div>
                    <div className="text-[11px] text-secondary">Push opens</div>
                    <div className="text-xl font-semibold leading-tight tabular-nums">
                        {pushOpened === null ? '-' : percentage(pushOpened, 1)}
                    </div>
                </div>
                <span className="mb-0.5 ml-auto text-right text-[11px] leading-snug text-tertiary">
                    Deliveries per email sent,
                    <br />
                    opens per push sent
                </span>
            </div>
            <MessagingDeliverabilityBar totals={totals} />
        </div>
    )
}

function HealthFront({
    overview,
    onChannels,
    onInspect,
    withChannelModal,
    wide,
}: {
    overview: MessagingOverviewApi
    onChannels: () => void
    onInspect?: () => void
    withChannelModal: boolean
    wide?: boolean
}): JSX.Element {
    const { health } = overview
    const status = STATUS_TAGS[health.status]
    const reasons = health.email_sending_paused
        ? health.status_reasons.filter((reason) => reason !== 'email_sending_paused')
        : health.status_reasons
    return (
        <div className="flex flex-col gap-3 p-4">
            <div className="flex flex-wrap items-center gap-2">
                <button
                    type="button"
                    className={clsx(
                        'group/title flex items-center gap-1.5 rounded text-left',
                        onInspect ? 'cursor-pointer' : 'cursor-default'
                    )}
                    onClick={onInspect}
                    disabled={!onInspect}
                    data-attr="prototype-health-title"
                >
                    <h3 className="m-0 text-sm font-semibold group-hover/title:underline">Messaging health</h3>
                    {onInspect && (
                        <IconArrowRight className="text-tertiary transition-transform group-hover/title:translate-x-0.5" />
                    )}
                </button>
                <Tooltip title={reasons.map((reason) => PROJECT_REASON_LABELS[reason]).join(' ') || undefined}>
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
                        onClick={onChannels}
                        data-attr="prototype-view-channels"
                    >
                        View channels
                    </LemonButton>
                    <AddChannelButton withModal={withChannelModal} />
                </div>
            </div>
            {health.email_sending_paused && (
                <LemonBanner type="error">
                    Email sending is paused for this project. Contact support to resume it.
                </LemonBanner>
            )}
            {reasons.length > 0 && (
                <p className="m-0 flex items-start gap-1.5 text-xs text-secondary">
                    <IconWarning className="mt-0.5 shrink-0 text-warning" />
                    <span>{reasons.map((reason) => PROJECT_REASON_LABELS[reason]).join(' ')}</span>
                </p>
            )}
            <div
                className={clsx(
                    'flex flex-col gap-3',
                    wide && 'gap-5 @min-[64rem]/main-content:grid @min-[64rem]/main-content:grid-cols-3'
                )}
            >
                <TierLimit overview={overview} />
                <div className="grid grid-cols-3 gap-2" data-attr="prototype-health-rates">
                    <RateTile
                        label="Hard bounce rate"
                        rate={health.hard_bounce_rate}
                        limit={health.max_bounce_rate}
                        help={`Emails the recipient's server refused for good. Sending is at risk from ${percentage(health.max_bounce_rate, 1)}.`}
                    />
                    <RateTile
                        label="Spam complaint rate"
                        rate={health.complaint_rate}
                        limit={health.max_complaint_rate}
                        help={`Emails people marked as spam. Sending is at risk from ${percentage(health.max_complaint_rate, 2)}.`}
                    />
                    <RateTile
                        label="Failure rate"
                        rate={health.failure_rate}
                        limit={null}
                        help="Emails that could not be sent, for example because of a bad address."
                    />
                </div>
                <Delivery overview={overview} wide={wide} />
            </div>
            {onInspect && (
                <LemonButton
                    size="small"
                    type="tertiary"
                    sideIcon={<IconArrowRight />}
                    onClick={onInspect}
                    className="-mb-1 self-end"
                    data-attr="prototype-inspect-health"
                >
                    Inspect health
                </LemonButton>
            )}
        </div>
    )
}

export function HealthCard({
    overview,
    onInspect,
    className,
    withChannelModal = true,
    wide = false,
}: {
    overview: MessagingOverviewApi
    /** Lays the allowance, rates and delivery side by side for a full-width row. */
    wide?: boolean
    /** Opens the full Reputation view. */
    onInspect?: () => void
    className?: string
    /** False while the real Channels view is mounted too, since it renders the same setup modal. */
    withChannelModal?: boolean
}): JSX.Element {
    const [flipped, setFlipped] = useState(false)
    return (
        <section
            className={clsx('relative min-w-0 [perspective:1800px]', className)}
            data-attr="prototype-health-card"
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
                    <HealthFront
                        overview={overview}
                        onChannels={() => setFlipped(true)}
                        onInspect={onInspect}
                        withChannelModal={withChannelModal}
                        wide={wide}
                    />
                </div>
                <div
                    className="absolute inset-0 overflow-y-auto rounded-lg border bg-surface-primary [backface-visibility:hidden]"
                    style={{ transform: 'rotateY(180deg)' }}
                    aria-hidden={!flipped}
                    {...(!flipped ? { inert: '' } : {})}
                    data-attr="prototype-health-back"
                >
                    {flipped && (
                        <div className="flex flex-col gap-3 p-4">
                            <div className="flex items-center gap-2">
                                <LemonButton
                                    size="xsmall"
                                    type="tertiary"
                                    icon={<IconArrowLeft />}
                                    onClick={() => setFlipped(false)}
                                    data-attr="prototype-back-to-health"
                                >
                                    Messaging health
                                </LemonButton>
                                <div className="ml-auto">
                                    <AddChannelButton withModal={false} />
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
