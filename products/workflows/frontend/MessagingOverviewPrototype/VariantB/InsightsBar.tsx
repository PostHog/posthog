// PROTOTYPE (throwaway): Variant B's compact top bar. A small funnel and three insights you can act on.
import { IconCopy, IconRewindPlay, IconSparkles, IconTrending, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSwitch } from '@posthog/lemon-ui'

import { LINKS, REPLAY_THEMES, SCANNED_SESSIONS, formatNumber, pct, projectStats } from '../prototypeData'
import { Delta } from '../shared/Delta'
import { FunnelChart } from '../shared/FunnelChart'
import { anomalies, topPerformers } from '../shared/insights'
import { usePrototypeState } from '../shared/PrototypeState'

function Pill({ icon, title, children }: { icon: JSX.Element; title: string; children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex min-w-0 flex-col gap-1 rounded-lg border bg-surface-primary p-3">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-secondary">
                {icon}
                {title}
            </div>
            {children}
        </div>
    )
}

export function InsightsBar(): JSX.Element {
    const { visible, timeframe, goal, select, createSimilar, scannerOn, setScannerOn } = usePrototypeState()
    const stats = projectStats(visible, timeframe, goal)
    const best = topPerformers(visible, timeframe, goal, 1)[0]
    const anomaly = anomalies(visible)[0]
    return (
        <section
            className="grid gap-3 rounded-lg border bg-surface-secondary p-3 @min-[64rem]/main-content:grid-cols-[minmax(0,5fr)_repeat(3,minmax(0,2fr))]"
            data-attr="messaging-insights-bar"
        >
            <div className="flex min-w-0 flex-col gap-1 rounded-lg border bg-surface-primary p-3">
                <div className="flex items-baseline gap-3 text-xs">
                    <span className="font-semibold text-secondary">Sent to converted</span>
                    <span className="tabular-nums">
                        <strong>{formatNumber(stats.sent)}</strong> sent{' '}
                        <Delta current={stats.sent} previous={stats.prevSent} />
                    </span>
                    <span className="tabular-nums">
                        <strong className="text-success">{formatNumber(stats.converted)}</strong> did{' '}
                        <code>{goal}</code>
                    </span>
                </div>
                <FunnelChart series={stats.series} height={64} showLegend={false} />
            </div>
            <Pill icon={<IconTrending className="text-success" />} title="Best activation lift">
                {best ? (
                    <>
                        <button
                            type="button"
                            className="cursor-pointer truncate text-left text-sm font-semibold hover:underline"
                            onClick={() => select(best.message.id)}
                        >
                            {best.message.name}
                        </button>
                        <div className="text-[11px] text-tertiary">
                            Clickers did the goal {best.lift.toFixed(1)}× as often as people who didn’t click.
                        </div>
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            icon={<IconCopy />}
                            onClick={() => createSimilar(best.message)}
                            className="mt-auto self-start"
                        >
                            Create similar
                        </LemonButton>
                    </>
                ) : (
                    <span className="text-xs text-tertiary">No sends for these filters.</span>
                )}
            </Pill>
            <Pill icon={<IconWarning className="text-warning" />} title="Anomaly">
                {anomaly ? (
                    <>
                        <button
                            type="button"
                            className="cursor-pointer truncate text-left text-sm font-semibold text-danger hover:underline"
                            onClick={() => select(anomaly.id)}
                        >
                            {anomaly.anomaly?.title} · {anomaly.name}
                        </button>
                        <div className="line-clamp-2 text-[11px] text-tertiary">{anomaly.anomaly?.detail}</div>
                    </>
                ) : (
                    <span className="text-xs text-tertiary">Nothing unusual.</span>
                )}
            </Pill>
            <Pill icon={<IconSparkles className="text-[var(--data-color-2)]" />} title="Replay Vision">
                <LemonSwitch
                    size="small"
                    checked={scannerOn}
                    onChange={setScannerOn}
                    label={scannerOn ? `Scanning · ${SCANNED_SESSIONS[timeframe]} sessions` : 'Scanner off'}
                    data-attr="messaging-replay-scanner"
                />
                {scannerOn && (
                    <div className="text-[11px] text-tertiary">
                        {pct(REPLAY_THEMES[0].share, 0)} reached the goal in the same session.
                    </div>
                )}
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    icon={<IconRewindPlay />}
                    to={LINKS.replay}
                    className="mt-auto self-start"
                    disabledReason={scannerOn ? undefined : 'Turn the scanner on first'}
                >
                    Watch replays
                </LemonButton>
            </Pill>
        </section>
    )
}
