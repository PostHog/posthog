// PROTOTYPE (throwaway): A1's insight band. Lift as clicked-versus-not bars you can read in one pass, and Replay
// Vision outcomes as cards with one bold takeaway each.
import { IconRewindPlay, IconSparkles, IconTrending } from '@posthog/icons'
import { LemonButton, LemonSwitch, Link } from '@posthog/lemon-ui'

import { LINKS, MESSAGES, SCANNED_SESSIONS, TIMEFRAME_LABEL, pct } from '../prototypeData'
import { topPerformers } from '../shared/insights'
import { TypeIcon } from '../shared/MessageBadges'
import { usePrototypeState } from '../shared/PrototypeState'
import { THEMES } from './replayThemes'

function LiftComparison(): JSX.Element {
    const { visible, timeframe, goal, window, openPeek } = usePrototypeState()
    const ranked = topPerformers(visible, timeframe, goal, window, 5)
    const scale = Math.max(0.01, ...ranked.map((r) => r.stats.convClicked))
    const best = ranked[0]
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-5"
            data-attr="messaging-top-performers"
        >
            <div className="flex items-center gap-2">
                <IconTrending className="text-lg text-success" />
                <h3 className="m-0 text-sm font-semibold">Best performers by activation lift</h3>
            </div>
            {best ? (
                <p className="m-0 text-base leading-snug">
                    People who clicked <strong>{best.message.name}</strong> did <code>{goal}</code>{' '}
                    <strong className="text-success">{best.lift.toFixed(1)}×</strong> as often as people who didn’t.
                </p>
            ) : (
                <p className="m-0 text-sm text-tertiary">No selected message sent anything in this timeframe.</p>
            )}
            <div className="flex items-center gap-4 text-[11px] text-tertiary">
                <span className="flex items-center gap-1">
                    <span className="h-2 w-4 rounded-sm bg-[#10b981]" /> Clicked, then converted
                </span>
                <span className="flex items-center gap-1">
                    <span className="h-2 w-4 rounded-sm bg-[#cbd5e1]" /> Didn’t click, converted anyway
                </span>
            </div>
            <ol className="m-0 flex list-none flex-col p-0">
                {ranked.map((r, index) => (
                    <li key={r.message.id}>
                        <button
                            type="button"
                            onClick={() => openPeek(r.message.id)}
                            className="grid w-full cursor-pointer grid-cols-[1.25rem_minmax(0,11rem)_minmax(0,1fr)_3.5rem] items-center gap-3 rounded-md px-2 py-2.5 text-left hover:bg-surface-secondary"
                        >
                            <span className="text-sm font-semibold text-tertiary tabular-nums">{index + 1}</span>
                            <span className="flex min-w-0 items-center gap-2">
                                <TypeIcon message={r.message} />
                                <span className="truncate text-sm font-medium">{r.message.name}</span>
                            </span>
                            <span className="flex flex-col gap-1">
                                <span className="flex items-center gap-2">
                                    <span
                                        className="h-2.5 rounded-sm bg-[#10b981]"
                                        style={{ width: `${(r.stats.convClicked / scale) * 100}%` }}
                                    />
                                    <span className="text-[11px] font-semibold tabular-nums">
                                        {pct(r.stats.convClicked, 0)}
                                    </span>
                                </span>
                                <span className="flex items-center gap-2">
                                    <span
                                        className="h-2.5 rounded-sm bg-[#cbd5e1]"
                                        style={{ width: `${(r.stats.convNoClick / scale) * 100}%` }}
                                    />
                                    <span className="text-[11px] text-tertiary tabular-nums">
                                        {pct(r.stats.convNoClick, 0)}
                                    </span>
                                </span>
                            </span>
                            <span className="text-right text-lg font-bold tabular-nums text-success">
                                {r.lift.toFixed(1)}×
                            </span>
                        </button>
                    </li>
                ))}
            </ol>
        </section>
    )
}

function ReplayOutcomes(): JSX.Element {
    const { scannerOn, setScannerOn, timeframe, openPeek, goal } = usePrototypeState()
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-5"
            data-attr="messaging-replay-vision"
        >
            <div className="flex items-center gap-2">
                <IconSparkles className="text-lg text-[#8b5cf6]" />
                <h3 className="m-0 text-sm font-semibold">What people did after clicking</h3>
                <LemonSwitch
                    className="ml-auto"
                    size="small"
                    checked={scannerOn}
                    onChange={setScannerOn}
                    label="Scan sessions"
                    data-attr="messaging-replay-scanner"
                />
            </div>
            {scannerOn ? (
                <>
                    <p className="m-0 text-base leading-snug">
                        <strong className="text-success">{pct(THEMES[0].share, 0)}</strong> reached <code>{goal}</code>{' '}
                        in the same session. <strong className="text-danger">{pct(THEMES[2].share, 0)}</strong> hit an
                        error first.
                    </p>
                    <p className="m-0 -mt-1 text-xs text-tertiary">
                        Replay Vision watched {SCANNED_SESSIONS[timeframe]} sessions that started from a click in the{' '}
                        {TIMEFRAME_LABEL[timeframe]}.
                    </p>
                    <div className="grid grid-cols-[repeat(2,minmax(0,1fr))] gap-2">
                        {THEMES.map((theme) => {
                            const example = MESSAGES.find((m) => m.id === theme.examples[0])
                            return (
                                <div key={theme.id} className="flex min-w-0 flex-col gap-1.5 rounded-lg border p-3">
                                    <div className="flex items-baseline gap-2">
                                        <span
                                            className="text-2xl font-bold tabular-nums"
                                            style={{ color: theme.color }}
                                        >
                                            {pct(theme.share, 0)}
                                        </span>
                                        <span className="text-xs font-semibold">{theme.takeaway}</span>
                                    </div>
                                    <div className="h-1.5 overflow-hidden rounded-full bg-surface-secondary">
                                        <div
                                            className="h-full rounded-full"
                                            style={{ width: `${theme.share * 100}%`, background: theme.color }}
                                        />
                                    </div>
                                    <div className="text-sm leading-snug">{theme.label}</div>
                                    <div className="mt-auto flex flex-wrap items-center gap-2">
                                        {example && (
                                            <Link
                                                onClick={() => openPeek(example.id)}
                                                subtle
                                                className="truncate text-[11px]"
                                            >
                                                Mostly {example.name}
                                            </Link>
                                        )}
                                        <LemonButton
                                            size="xsmall"
                                            type="secondary"
                                            icon={<IconRewindPlay />}
                                            to={LINKS.replay}
                                            className="ml-auto shrink-0"
                                        >
                                            Watch replay
                                        </LemonButton>
                                    </div>
                                </div>
                            )
                        })}
                    </div>
                </>
            ) : (
                <div className="flex flex-1 flex-col items-start justify-center gap-2 rounded-lg border border-dashed p-4">
                    <p className="m-0 text-sm font-medium">The scanner is off.</p>
                    <p className="m-0 text-xs text-secondary">
                        Turn it on to watch sessions that start from a click and see what people did next, grouped into
                        outcomes.
                    </p>
                    <LemonButton size="small" type="secondary" onClick={() => setScannerOn(true)}>
                        Turn on scanning
                    </LemonButton>
                </div>
            )}
        </section>
    )
}

export function InsightsEditorial(): JSX.Element {
    return (
        <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
            <LiftComparison />
            <ReplayOutcomes />
        </div>
    )
}
