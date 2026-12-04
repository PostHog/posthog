// PROTOTYPE (throwaway): Messaging health for the selected messages. "View channels" flips the card in place to
// manage email domains and push credentials, so setup never leaves the page.
import { useState } from 'react'

import { IconArrowLeft, IconCheckCircle, IconPlus, IconWarning } from '@posthog/icons'
import { LemonButton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import { EMAIL_LIMIT, TIMEFRAME_LABEL, formatNumber, healthFor, pct } from '../prototypeData'
import { usePrototypeState } from '../shared/PrototypeState'
import { ChannelsView } from './ChannelsView'

const SEGMENTS = [
    { key: 'delivered', label: 'Delivered', color: '#10b981', help: 'Accepted by the inbox, or by Apple or Google.' },
    { key: 'bounced', label: 'Bounced', color: '#ef4444', help: 'Emails the inbox refused.' },
    { key: 'noDevice', label: 'No device', color: '#f59e0b', help: 'Pushes to people with no registered phone.' },
    { key: 'failed', label: 'Failed', color: '#8b5cf6', help: 'Apple or Google returned an error.' },
    { key: 'rejected', label: 'Rejected', color: '#64748b', help: 'Sends we stopped, like unsubscribed people.' },
] as const

function HealthFront({ onChannels }: { onChannels: () => void }): JSX.Element {
    const { visible, timeframe } = usePrototypeState()
    const health = healthFor(visible, timeframe)
    const total = Math.max(1, health.sent + health.rejected)
    const used = EMAIL_LIMIT.usedToday / EMAIL_LIMIT.dailyLimit
    return (
        <div className="flex h-full flex-col gap-3 p-4">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Messaging health</h3>
                {health.status === 'healthy' ? (
                    <LemonTag type="success" size="small" icon={<IconCheckCircle />}>
                        Healthy
                    </LemonTag>
                ) : (
                    <Tooltip title={health.reasons.join(' · ')}>
                        <LemonTag type="warning" size="small" icon={<IconWarning />}>
                            Needs attention
                        </LemonTag>
                    </Tooltip>
                )}
                <div className="ml-auto flex gap-1">
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        onClick={onChannels}
                        data-attr="messaging-view-channels"
                    >
                        View channels
                    </LemonButton>
                    <LemonButton size="xsmall" type="tertiary" icon={<IconPlus />} onClick={onChannels}>
                        Add channel
                    </LemonButton>
                </div>
            </div>
            <div>
                <div className="flex items-baseline justify-between text-xs">
                    <span className="font-medium">{EMAIL_LIMIT.tier} email limit</span>
                    <span className="tabular-nums text-secondary">
                        {formatNumber(EMAIL_LIMIT.usedToday)} / {formatNumber(EMAIL_LIMIT.dailyLimit)} today
                    </span>
                </div>
                <LemonProgress percent={used * 100} className="mt-1" />
                <p className="m-0 mt-1 text-[11px] text-tertiary">{EMAIL_LIMIT.explanation}</p>
            </div>
            <div className="grid grid-cols-2 gap-2">
                <div className="rounded-lg bg-surface-secondary p-2.5">
                    <div className="text-[11px] text-secondary">Bounce rate</div>
                    <div
                        className={`text-xl font-semibold tabular-nums ${health.bounceRate > 0.02 ? 'text-danger' : ''}`}
                        data-attr="messaging-health-bounce"
                    >
                        {pct(health.bounceRate)}
                    </div>
                    <div className="text-[11px] text-tertiary">Emails the inbox refused. Keep it under 2%.</div>
                </div>
                <div className="rounded-lg bg-surface-secondary p-2.5">
                    <div className="text-[11px] text-secondary">Rejected</div>
                    <div className="text-xl font-semibold tabular-nums">{pct(health.rejectRate)}</div>
                    <div className="text-[11px] text-tertiary">Sends we stopped before sending.</div>
                </div>
            </div>
            <div className="mt-auto">
                <div className="mb-1 flex items-baseline justify-between text-xs">
                    <span className="font-medium">Deliverability</span>
                    <span className="text-tertiary">
                        {formatNumber(health.sent)} sends · {pct(health.share, 0)} of all, {TIMEFRAME_LABEL[timeframe]}
                    </span>
                </div>
                <div className="flex h-2.5 overflow-hidden rounded-full bg-surface-secondary">
                    {SEGMENTS.map((seg) => (
                        <div
                            key={seg.key}
                            style={{ width: `${(health[seg.key] / total) * 100}%`, background: seg.color }}
                            title={`${seg.label}: ${formatNumber(health[seg.key])}`}
                        />
                    ))}
                </div>
                <div className="mt-1.5 grid grid-cols-3 gap-x-2 gap-y-0.5 text-[11px]">
                    {SEGMENTS.map((seg) => (
                        <Tooltip key={seg.key} title={seg.help}>
                            <span className="flex items-center gap-1 truncate">
                                <span className="size-2 shrink-0 rounded-sm" style={{ background: seg.color }} />
                                {seg.label}
                                <span className="ml-auto font-semibold tabular-nums">
                                    {pct(health[seg.key] / total)}
                                </span>
                            </span>
                        </Tooltip>
                    ))}
                </div>
            </div>
        </div>
    )
}

export function HealthCard(): JSX.Element {
    const [flipped, setFlipped] = useState(false)
    return (
        <section className="relative h-full min-h-[24rem] [perspective:1600px]" data-attr="messaging-health-card">
            <div
                className="absolute inset-0 transition-transform duration-500 [transform-style:preserve-3d] motion-reduce:transition-none"
                style={{ transform: flipped ? 'rotateY(180deg)' : 'none' }}
            >
                <div
                    className="absolute inset-0 overflow-y-auto rounded-lg border bg-surface-primary [backface-visibility:hidden]"
                    aria-hidden={flipped}
                >
                    {!flipped && <HealthFront onChannels={() => setFlipped(true)} />}
                </div>
                <div
                    className="absolute inset-0 overflow-y-auto rounded-lg border bg-surface-primary [backface-visibility:hidden]"
                    style={{ transform: 'rotateY(180deg)' }}
                    aria-hidden={!flipped}
                >
                    {flipped && (
                        <div className="flex flex-col gap-3 p-4">
                            <div className="flex items-center gap-2">
                                <LemonButton
                                    size="xsmall"
                                    type="tertiary"
                                    icon={<IconArrowLeft />}
                                    onClick={() => setFlipped(false)}
                                    data-attr="messaging-back-to-health"
                                >
                                    Messaging health
                                </LemonButton>
                            </div>
                            <ChannelsView />
                        </div>
                    )}
                </div>
            </div>
        </section>
    )
}
