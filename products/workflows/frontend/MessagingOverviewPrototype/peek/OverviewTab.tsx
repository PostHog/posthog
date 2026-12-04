// PROTOTYPE (throwaway): the Peek's first tab. Preview, the numbers that matter, the funnel, trends, and replays.
import { IconRewindPlay, IconSparkles } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import {
    LINKS,
    Message,
    TIMEFRAME_LABEL,
    VERDICT,
    formatNumber,
    liftX,
    messageStats,
    observationsFor,
    pct,
} from '../prototypeData'
import { Delta } from '../shared/Delta'
import { FunnelSteps, funnelSteps } from '../shared/FunnelSteps'
import { LiftLine } from '../shared/LiftLine'
import { MessagePreview } from '../shared/MessagePreview'
import { MetricTile } from '../shared/MetricTile'
import { usePrototypeState } from '../shared/PrototypeState'
import { Sparkline } from '../shared/Sparkline'

export function OverviewTab({ message }: { message: Message }): JSX.Element {
    const { timeframe, goal, window, scannerOn, setScannerOn } = usePrototypeState()
    const stats = messageStats(message, timeframe, goal, window)
    const isPush = message.channel === 'push'
    const hasSends = stats.sent > 0
    const anomalyFrom = stats.series.findIndex((p) => !!p.anomaly)
    const observations = observationsFor(message, goal)

    return (
        <div className="flex flex-col gap-6" data-attr="messaging-peek-overview">
            {message.anomaly && (
                <div className="rounded-lg border border-danger bg-danger-highlight p-3 text-sm">
                    <strong>{message.anomaly.title}.</strong> {message.anomaly.detail}
                </div>
            )}
            <div className="grid gap-6 @min-[48rem]/inspector:grid-cols-[minmax(0,5fr)_minmax(0,6fr)]">
                <MessagePreview message={message} />
                {hasSends ? (
                    <div className="grid grid-cols-2 content-start gap-2">
                        <MetricTile
                            label="Sent"
                            value={formatNumber(stats.sent)}
                            extra={<Delta current={stats.sent} previous={stats.prevSent} />}
                            help={isPush ? 'Accepted by Apple or Google.' : 'Emails that left PostHog.'}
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
                            help={isPush ? 'Share of sent pushes someone tapped.' : 'Share of delivered emails opened.'}
                        />
                        <MetricTile
                            label="Click rate"
                            value={pct(stats.clickRate)}
                            tone={message.anomaly?.kind === 'click_drop' ? 'danger' : undefined}
                            help="Share of delivered with a link click or tap."
                        />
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
                    <div className="self-start rounded-lg border border-dashed p-4 text-sm text-secondary">
                        No sends in the {TIMEFRAME_LABEL[timeframe]}. Stats show up here after the first send.
                    </div>
                )}
            </div>

            {hasSends && (
                <section className="flex flex-col gap-3">
                    <h3 className="m-0 text-sm font-semibold">Funnel</h3>
                    <FunnelSteps steps={funnelSteps(stats, goal, message.channel)} />
                    <LiftLine
                        clicked={stats.convClicked}
                        noClick={stats.convNoClick}
                        goal={goal}
                        window={window}
                        action={isPush ? 'tapped' : 'clicked'}
                    />
                </section>
            )}

            {hasSends && (
                <section className="grid gap-3 @min-[40rem]/inspector:grid-cols-2">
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
                            color="#64748b"
                            height={48}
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
                            color="#f59e0b"
                            height={48}
                            highlightFrom={message.anomaly?.kind === 'click_drop' ? anomalyFrom : undefined}
                        />
                    </div>
                </section>
            )}

            <section className="flex flex-col gap-2">
                <div className="flex items-center gap-2">
                    <IconSparkles className="text-[#8b5cf6]" />
                    <h3 className="m-0 text-sm font-semibold">
                        What people did after {isPush ? 'tapping' : 'clicking'}
                    </h3>
                </div>
                {!scannerOn ? (
                    <div className="flex items-center gap-2 rounded-lg border border-dashed p-3 text-xs text-secondary">
                        Replay Vision scanning is off for this project.
                        <LemonButton size="xsmall" type="secondary" onClick={() => setScannerOn(true)}>
                            Turn on
                        </LemonButton>
                    </div>
                ) : observations.length === 0 ? (
                    <div className="rounded-lg border border-dashed p-3 text-xs text-secondary">
                        Nothing to watch yet. Replay Vision reads sessions that start from a click on this message.
                    </div>
                ) : (
                    <ul className="m-0 grid list-none gap-2 p-0 @min-[48rem]/inspector:grid-cols-3">
                        {observations.map((o) => (
                            <li key={o.id} className="flex flex-col gap-2 rounded-lg border p-3 text-sm">
                                <div className="flex items-center gap-2">
                                    <LemonTag type={VERDICT[o.verdict].type} size="small">
                                        Reached {goal}? {VERDICT[o.verdict].label}
                                    </LemonTag>
                                    <span className="ml-auto text-[11px] text-tertiary">
                                        {Math.round(o.minutesAgo / 60) || 1}h ago
                                    </span>
                                </div>
                                <div className="flex-1">{o.reasoning}</div>
                                <LemonButton
                                    size="xsmall"
                                    type="secondary"
                                    icon={<IconRewindPlay />}
                                    to={LINKS.replay}
                                    className="self-start"
                                >
                                    Watch replay
                                </LemonButton>
                            </li>
                        ))}
                    </ul>
                )}
            </section>
        </div>
    )
}
