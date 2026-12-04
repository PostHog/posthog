// PROTOTYPE (throwaway): A2's insight band. A spotlight strip of big signals, then a lift ladder that places every
// message on one scale, next to one bar that splits what people did after clicking.
import { IconRewindPlay, IconSparkles, IconTrending, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSwitch, Tooltip } from '@posthog/lemon-ui'

import { LINKS, MESSAGES, SCANNED_SESSIONS, formatNumber, pct } from '../prototypeData'
import { topPerformers } from '../shared/insights'
import { TypeIcon } from '../shared/MessageBadges'
import { usePrototypeState } from '../shared/PrototypeState'
import { THEMES } from './replayThemes'

const TYPE_COLOR = { workflow: '#2563eb', broadcast: '#f59e0b', transactional: '#8b5cf6' } as const

function Signal({
    tone,
    eyebrow,
    big,
    children,
    onClick,
}: {
    tone: string
    eyebrow: React.ReactNode
    big: string
    children: React.ReactNode
    onClick?: () => void
}): JSX.Element {
    return (
        <div
            onClick={onClick}
            role={onClick ? 'button' : undefined}
            tabIndex={onClick ? 0 : undefined}
            onKeyDown={onClick ? (event) => event.key === 'Enter' && onClick() : undefined}
            className={`relative flex min-w-0 flex-col gap-1 overflow-hidden rounded-xl border p-4 ${onClick ? 'cursor-pointer hover:shadow-md' : ''}`}
            style={{ background: `linear-gradient(135deg, ${tone}1f, transparent 70%)`, borderColor: `${tone}55` }}
        >
            <div
                className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide"
                style={{ color: tone }}
            >
                {eyebrow}
            </div>
            <div className="text-4xl font-black leading-none tabular-nums" style={{ color: tone }}>
                {big}
            </div>
            {children}
        </div>
    )
}

function Spotlight(): JSX.Element {
    const { visible, timeframe, goal, window, openPeek, scannerOn } = usePrototypeState()
    const ranked = topPerformers(visible, timeframe, goal, window, 20)
    const best = ranked[0]
    const most = [...ranked].sort((a, b) => b.stats.converted - a.stats.converted)[0]
    const error = THEMES.find((t) => t.id === 'error')
    const errorMessage = MESSAGES.find((m) => m.id === error?.examples[0])
    return (
        <div className="grid gap-3 @min-[64rem]/main-content:grid-cols-4" data-attr="messaging-spotlight">
            <Signal
                tone="#10b981"
                eyebrow={
                    <>
                        <IconTrending /> Top lift
                    </>
                }
                big={best ? `${best.lift.toFixed(1)}×` : '–'}
                onClick={best ? () => openPeek(best.message.id) : undefined}
            >
                <div className="truncate text-sm font-semibold">{best?.message.name ?? 'No sends'}</div>
                <div className="text-xs text-secondary">Clickers did {goal} this much more often.</div>
            </Signal>
            <Signal
                tone="#2563eb"
                eyebrow="Most conversions"
                big={most ? formatNumber(most.stats.converted) : '–'}
                onClick={most ? () => openPeek(most.message.id) : undefined}
            >
                <div className="truncate text-sm font-semibold">{most?.message.name ?? 'No sends'}</div>
                <div className="text-xs text-secondary">People who did {goal} after clicking.</div>
            </Signal>
            <Signal
                tone="#8b5cf6"
                eyebrow={
                    <>
                        <IconSparkles /> After the click
                    </>
                }
                big={scannerOn ? pct(THEMES[0].share, 0) : 'Off'}
            >
                <div className="text-sm font-semibold">
                    {scannerOn ? 'reached the goal in the same session' : 'Replay Vision is off'}
                </div>
                <div className="mt-1 flex h-2 overflow-hidden rounded-full">
                    {THEMES.map((t) => (
                        <div
                            key={t.id}
                            style={{ width: `${t.share * 100}%`, background: scannerOn ? t.color : '#cbd5e1' }}
                        />
                    ))}
                </div>
            </Signal>
            <Signal
                tone="#ef4444"
                eyebrow={
                    <>
                        <IconWarning /> Watch out
                    </>
                }
                big={pct(error?.share ?? 0, 0)}
            >
                <div className="text-sm font-semibold">hit an error on the linked page</div>
                <div className="flex items-center gap-2">
                    <span className="truncate text-xs text-secondary">Mostly {errorMessage?.name}</span>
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
            </Signal>
        </div>
    )
}

function LiftLadder(): JSX.Element {
    const { visible, timeframe, goal, window, openPeek } = usePrototypeState()
    const ranked = topPerformers(visible, timeframe, goal, window, 20)
    const maxLift = Math.max(5, ...ranked.map((r) => Math.ceil(r.lift)))
    const maxSent = Math.max(1, ...ranked.map((r) => r.stats.sent))
    const x = (lift: number): number => ((lift - 1) / (maxLift - 1)) * 100
    return (
        <section
            className="flex flex-col gap-3 rounded-xl border bg-surface-primary p-5"
            data-attr="messaging-top-performers"
        >
            <div>
                <h3 className="m-0 text-sm font-semibold">Lift ladder</h3>
                <p className="m-0 text-xs text-secondary">
                    Every message on one scale: how much more often clickers did <code>{goal}</code>. Bigger dots sent
                    more.
                </p>
            </div>
            <div className="relative mt-2 flex flex-col gap-1.5">
                {ranked.map((r) => (
                    <button
                        key={r.message.id}
                        type="button"
                        onClick={() => openPeek(r.message.id)}
                        className="group relative flex h-7 cursor-pointer items-center rounded hover:bg-surface-secondary"
                    >
                        <span className="absolute inset-x-0 top-1/2 h-px bg-[var(--color-border-primary)]" />
                        <Tooltip
                            title={`${r.message.name}: ${r.lift.toFixed(1)}× lift, ${formatNumber(r.stats.sent)} sent`}
                        >
                            <span
                                className="absolute top-1/2 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white shadow"
                                style={{
                                    left: `${Math.min(97, Math.max(3, x(r.lift)))}%`,
                                    width: 10 + Math.sqrt(r.stats.sent / maxSent) * 16,
                                    height: 10 + Math.sqrt(r.stats.sent / maxSent) * 16,
                                    background: r.message.channel === 'push' ? '#10b981' : TYPE_COLOR[r.message.source],
                                }}
                            />
                        </Tooltip>
                        <span
                            className="absolute top-1/2 -translate-y-1/2 truncate text-[11px] font-medium"
                            style={
                                x(r.lift) > 55
                                    ? { right: `${100 - x(r.lift) + 3}%`, maxWidth: '45%', textAlign: 'right' }
                                    : { left: `${x(r.lift) + 3}%`, maxWidth: '45%' }
                            }
                        >
                            {r.message.name} · {r.lift.toFixed(1)}×
                        </span>
                    </button>
                ))}
            </div>
            <div className="flex justify-between text-[10px] text-tertiary">
                {Array.from({ length: maxLift }, (_, i) => (
                    <span key={i}>{i + 1}×</span>
                ))}
            </div>
            <div className="flex flex-wrap gap-3 text-[11px] text-tertiary">
                {(['workflow', 'broadcast', 'transactional'] as const).map((s) => (
                    <span key={s} className="flex items-center gap-1 capitalize">
                        <span className="size-2 rounded-full" style={{ background: TYPE_COLOR[s] }} /> {s} email
                    </span>
                ))}
                <span className="flex items-center gap-1">
                    <span className="size-2 rounded-full bg-[#10b981]" /> Push
                </span>
            </div>
        </section>
    )
}

function PostClickSplit(): JSX.Element {
    const { scannerOn, setScannerOn, timeframe, openPeek } = usePrototypeState()
    return (
        <section
            className="flex flex-col gap-3 rounded-xl border bg-surface-primary p-5"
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
            <p className="m-0 text-xs text-secondary">
                {scannerOn
                    ? `Replay Vision watched ${SCANNED_SESSIONS[timeframe]} sessions that started from a click.`
                    : 'The scanner is off. Turn it on to see what people did after clicking.'}
            </p>
            <div className={`flex h-10 overflow-hidden rounded-lg ${scannerOn ? '' : 'opacity-30 grayscale'}`}>
                {THEMES.map((t) => (
                    <div
                        key={t.id}
                        className="flex items-center justify-center text-sm font-bold text-white"
                        style={{ width: `${t.share * 100}%`, background: t.color }}
                        title={t.label}
                    >
                        {pct(t.share, 0)}
                    </div>
                ))}
            </div>
            <ul className="m-0 flex list-none flex-col gap-1 p-0">
                {THEMES.map((t) => {
                    const example = MESSAGES.find((m) => m.id === t.examples[0])
                    return (
                        <li
                            key={t.id}
                            className="flex items-center gap-2 rounded px-1 py-1.5 hover:bg-surface-secondary"
                        >
                            <span className="size-3 shrink-0 rounded-sm" style={{ background: t.color }} />
                            <span className="min-w-0 flex-1">
                                <span className="block text-sm font-semibold">{t.takeaway}</span>
                                <span className="block truncate text-xs text-secondary">{t.label}</span>
                            </span>
                            {example && (
                                <button
                                    type="button"
                                    onClick={() => openPeek(example.id)}
                                    className="flex shrink-0 cursor-pointer items-center gap-1 rounded px-1 text-[11px] text-secondary hover:text-primary"
                                    title={`Open ${example.name}`}
                                >
                                    <TypeIcon message={example} />
                                </button>
                            )}
                            <LemonButton
                                size="xsmall"
                                type="secondary"
                                icon={<IconRewindPlay />}
                                to={LINKS.replay}
                                disabledReason={scannerOn ? undefined : 'Turn the scanner on first'}
                            >
                                Watch replay
                            </LemonButton>
                        </li>
                    )
                })}
            </ul>
        </section>
    )
}

export function InsightsSignals(): JSX.Element {
    return (
        <div className="flex flex-col gap-4">
            <Spotlight />
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
                <LiftLadder />
                <PostClickSplit />
            </div>
        </div>
    )
}
