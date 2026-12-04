// PROTOTYPE (throwaway): everything about one message for the chosen timeframe and goal.
import { useState } from 'react'

import { IconCopy, IconExternal, IconRewindPlay, IconSparkles, IconX } from '@posthog/icons'
import { LemonButton, LemonTag, Link } from '@posthog/lemon-ui'

import {
    LINKS,
    Message,
    TIMEFRAME_LABEL,
    VERDICT,
    editorLink,
    formatNumber,
    liftX,
    messageStats,
    observationsFor,
    pct,
    sampleSends,
} from '../prototypeData'
import { Delta } from './Delta'
import { FunnelSteps, funnelSteps } from './FunnelSteps'
import { LiftLine } from './LiftLine'
import { MessagePreview } from './MessagePreview'
import { ChannelIcon, MessageTags } from './MessageTags'
import { MetricTile } from './MetricTile'
import { usePrototypeState } from './PrototypeState'
import { Sparkline } from './Sparkline'

export function MessageInspector({ message, onClose }: { message: Message; onClose?: () => void }): JSX.Element {
    const { timeframe, goal, scannerOn, setScannerOn, createSimilar } = usePrototypeState()
    const [showSends, setShowSends] = useState(false)
    const stats = messageStats(message, timeframe, goal)
    const isPush = message.channel === 'push'
    const hasSends = stats.sent > 0
    const anomalyFrom = stats.series.findIndex((p) => !!p.anomaly)
    const observations = observationsFor(message, goal)

    return (
        <div className="flex flex-col gap-5" data-attr="messaging-inspector">
            <header className="flex flex-col gap-2">
                <div className="flex items-start gap-2">
                    <ChannelIcon message={message} className="mt-1 shrink-0 text-xl text-secondary" />
                    <div className="min-w-0 flex-1">
                        <h2 className="m-0 text-lg font-semibold leading-tight">{message.name}</h2>
                        <div className="text-xs text-secondary">
                            {message.sourceName}
                            {message.schedule ? ` · ${message.schedule}` : ''}
                        </div>
                    </div>
                    {onClose && (
                        <LemonButton size="small" icon={<IconX />} onClick={onClose} aria-label="Close inspector" />
                    )}
                </div>
                <MessageTags message={message} />
                <div className="flex flex-wrap gap-2">
                    <LemonButton
                        type="primary"
                        size="small"
                        icon={<IconCopy />}
                        onClick={() => createSimilar(message)}
                        data-attr="messaging-create-similar"
                    >
                        Create similar
                    </LemonButton>
                    <LemonButton type="secondary" size="small" icon={<IconExternal />} to={editorLink(message)}>
                        Open in editor
                    </LemonButton>
                </div>
                {message.anomaly && (
                    <div className="rounded border border-danger bg-danger-highlight p-2 text-xs">
                        <strong>{message.anomaly.title}.</strong> {message.anomaly.detail}
                    </div>
                )}
            </header>

            <div className="grid gap-4 @min-[40rem]/inspector:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
                <MessagePreview message={message} compact />
                <div className="flex flex-col gap-2">
                    <div className="text-xs text-secondary">
                        {TIMEFRAME_LABEL[timeframe][0].toUpperCase() + TIMEFRAME_LABEL[timeframe].slice(1)}, against the
                        period before
                    </div>
                    {hasSends ? (
                        <div className="grid grid-cols-2 gap-2">
                            <MetricTile
                                label="Sent"
                                value={formatNumber(stats.sent)}
                                extra={<Delta current={stats.sent} previous={stats.prevSent} />}
                                help={
                                    isPush
                                        ? 'Accepted by Apple or Google. They don’t confirm the phone got it.'
                                        : 'Emails that left PostHog.'
                                }
                            />
                            {isPush ? (
                                <MetricTile
                                    label="No device"
                                    value={pct(stats.noDevice / Math.max(1, stats.sent), 0)}
                                    tone={message.anomaly?.kind === 'no_device_jump' ? 'danger' : undefined}
                                    help="People with no registered phone, so nothing was sent."
                                />
                            ) : (
                                <MetricTile
                                    label="Bounce rate"
                                    value={pct(stats.bounceRate)}
                                    tone={message.anomaly?.kind === 'bounce_spike' ? 'danger' : undefined}
                                    help="Emails the inbox refused. Keep it under 2%."
                                />
                            )}
                            <MetricTile
                                label={isPush ? 'Tap rate' : 'Open rate'}
                                value={pct(stats.openRate, 0)}
                                help={
                                    isPush
                                        ? 'Share of sent pushes someone tapped.'
                                        : 'Share of delivered emails opened.'
                                }
                            />
                            {isPush ? (
                                <MetricTile
                                    label="Failed"
                                    value={formatNumber(stats.failed)}
                                    help="Apple or Google returned an error, often an expired token."
                                />
                            ) : (
                                <MetricTile
                                    label="Click rate"
                                    value={pct(stats.clickRate)}
                                    tone={message.anomaly?.kind === 'click_drop' ? 'danger' : undefined}
                                    help="Share of delivered emails with a link click."
                                />
                            )}
                            <MetricTile
                                label="Conversion"
                                value={pct(stats.conversionRate)}
                                extra={<Delta current={stats.conversionRate} previous={stats.prevConversionRate} />}
                                help={`Share of delivered that did ${goal} after a click.`}
                            />
                            <MetricTile
                                label="Activation lift"
                                value={liftX(stats.convClicked, stats.convNoClick)}
                                tone="success"
                                help="How much more often people who clicked did the goal."
                            />
                        </div>
                    ) : (
                        <div className="rounded border border-dashed p-4 text-sm text-secondary">
                            No sends in the {TIMEFRAME_LABEL[timeframe]}. Stats show up here after the first send.
                        </div>
                    )}
                </div>
            </div>

            {hasSends && (
                <section className="flex flex-col gap-3">
                    <h3 className="m-0 text-sm font-semibold">Funnel</h3>
                    <FunnelSteps steps={funnelSteps(stats, goal, message.channel)} />
                    <LiftLine
                        clicked={stats.convClicked}
                        noClick={stats.convNoClick}
                        goal={goal}
                        action={isPush ? 'tapped' : 'clicked'}
                    />
                </section>
            )}

            {hasSends && (
                <section className="grid grid-cols-2 gap-3">
                    <div className="rounded-lg border p-3">
                        <div className="text-xs font-medium">
                            {isPush ? 'Sends over time' : 'Bounce rate over time'}
                        </div>
                        <div className="mb-1 text-[11px] text-tertiary">
                            {isPush ? 'Pushes accepted by Apple or Google.' : 'Share of sends the inbox refused.'}
                        </div>
                        <Sparkline
                            values={stats.series.map((p) =>
                                isPush ? p.sent : p.sent ? (p.sent - p.delivered) / p.sent : 0
                            )}
                            color="var(--data-color-5)"
                            highlightFrom={message.anomaly?.kind === 'bounce_spike' ? anomalyFrom : undefined}
                        />
                    </div>
                    <div className="rounded-lg border p-3">
                        <div className="text-xs font-medium">
                            {isPush ? 'Tap rate over time' : 'Click rate over time'}
                        </div>
                        <div className="mb-1 text-[11px] text-tertiary">
                            {isPush ? 'Share of sent pushes tapped.' : 'Share of delivered emails with a click.'}
                        </div>
                        <Sparkline
                            values={stats.series.map((p) => (p.delivered ? p.clicked / p.delivered : 0))}
                            color="var(--data-color-11)"
                            highlightFrom={message.anomaly?.kind === 'click_drop' ? anomalyFrom : undefined}
                        />
                    </div>
                </section>
            )}

            <section className="flex flex-col gap-2">
                <div className="flex items-center gap-2">
                    <IconSparkles className="text-[var(--data-color-2)]" />
                    <h3 className="m-0 text-sm font-semibold">
                        What people did after {isPush ? 'tapping' : 'clicking'}
                    </h3>
                </div>
                {!scannerOn ? (
                    <div className="flex items-center gap-2 rounded border border-dashed p-3 text-xs text-secondary">
                        Replay Vision scanning is off for this project.
                        <LemonButton size="xsmall" type="secondary" onClick={() => setScannerOn(true)}>
                            Turn on
                        </LemonButton>
                    </div>
                ) : observations.length === 0 ? (
                    <div className="rounded border border-dashed p-3 text-xs text-secondary">
                        Nothing to watch yet. Replay Vision reads sessions that start from a click on this message.
                    </div>
                ) : (
                    <ul className="m-0 flex list-none flex-col gap-2 p-0">
                        {observations.map((o) => (
                            <li key={o.id} className="flex items-start gap-2 rounded border p-2.5 text-sm">
                                <LemonTag type={VERDICT[o.verdict].type} size="small" className="mt-0.5">
                                    {VERDICT[o.verdict].label}
                                </LemonTag>
                                <div className="min-w-0 flex-1">
                                    <div>{o.reasoning}</div>
                                    <div className="text-[11px] text-tertiary">
                                        Did they reach <code>{goal}</code>? · {Math.round(o.minutesAgo / 60) || 1}h ago
                                    </div>
                                </div>
                                <LemonButton size="xsmall" type="tertiary" icon={<IconRewindPlay />} to={LINKS.replay}>
                                    Watch replay
                                </LemonButton>
                            </li>
                        ))}
                    </ul>
                )}
            </section>

            {hasSends && (
                <section className="flex flex-col gap-2 border-t pt-3">
                    <LemonButton
                        size="small"
                        type="tertiary"
                        onClick={() => setShowSends(!showSends)}
                        className="self-start"
                    >
                        {showSends ? 'Hide individual sends' : 'View individual sends'}
                    </LemonButton>
                    {showSends && (
                        <div className="flex flex-col gap-1">
                            {sampleSends(message).map((send) => (
                                <div
                                    key={send.id}
                                    className="flex items-center gap-2 rounded px-2 py-1 text-xs odd:bg-surface-secondary"
                                >
                                    <span className="flex-1 truncate font-mono">{send.to}</span>
                                    <LemonTag
                                        size="small"
                                        type={
                                            send.status === 'Bounced' || send.status === 'No device'
                                                ? 'danger'
                                                : 'muted'
                                        }
                                    >
                                        {send.status}
                                    </LemonTag>
                                    <span className="w-16 text-right text-tertiary">{send.minutesAgo} min ago</span>
                                </div>
                            ))}
                            <Link to={LINKS.transactionalLog} className="mt-1 text-xs">
                                Open the full send log
                            </Link>
                        </div>
                    )}
                </section>
            )}
        </div>
    )
}
