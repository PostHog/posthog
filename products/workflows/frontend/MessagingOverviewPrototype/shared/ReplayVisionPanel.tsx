// PROTOTYPE (throwaway): Replay Vision watches the sessions that started from a click and groups what people did.
import { IconRewindPlay, IconSparkles } from '@posthog/icons'
import { LemonButton, LemonSwitch, LemonTag, Link } from '@posthog/lemon-ui'

import { LINKS, MESSAGES, REPLAY_THEMES, SCANNED_SESSIONS, TIMEFRAME_LABEL, pct } from '../prototypeData'
import { usePrototypeState } from './PrototypeState'

export function ReplayVisionPanel({
    compact = false,
    title = 'What people did after clicking',
}: {
    compact?: boolean
    title?: string
}): JSX.Element {
    const { scannerOn, setScannerOn, timeframe, select, goal } = usePrototypeState()
    return (
        <section
            className="flex h-full flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-replay-vision"
        >
            <div className="flex items-center gap-2">
                <IconSparkles className="text-lg text-[var(--data-color-2)]" />
                <h3 className="m-0 text-sm font-semibold">{title}</h3>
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
                    <p className="m-0 text-xs text-secondary">
                        Replay Vision watched {SCANNED_SESSIONS[timeframe]} sessions that started from a message in the{' '}
                        {TIMEFRAME_LABEL[timeframe]} and grouped what people did. Goal: <code>{goal}</code>.
                    </p>
                    <ul className="m-0 flex list-none flex-col gap-2 p-0">
                        {(compact ? REPLAY_THEMES.slice(0, 3) : REPLAY_THEMES).map((theme) => {
                            const example = MESSAGES.find((m) => m.id === theme.examples[0])
                            return (
                                <li key={theme.id} className="flex flex-col gap-1 rounded border p-2">
                                    <div className="flex items-center gap-2 text-sm">
                                        <LemonTag type={theme.tone} size="small">
                                            {pct(theme.share, 0)}
                                        </LemonTag>
                                        <span className="flex-1 font-medium">{theme.label}</span>
                                        <LemonButton
                                            size="xsmall"
                                            type="tertiary"
                                            icon={<IconRewindPlay />}
                                            to={LINKS.replay}
                                        >
                                            Watch replay
                                        </LemonButton>
                                    </div>
                                    <div className="relative h-1.5 overflow-hidden rounded bg-surface-secondary">
                                        <div
                                            className="absolute inset-y-0 left-0 rounded bg-[var(--data-color-2)]"
                                            style={{ width: `${theme.share * 100}%` }}
                                        />
                                    </div>
                                    {example && (
                                        <div className="text-[11px] text-tertiary">
                                            Most often after{' '}
                                            <Link onClick={() => select(example.id)} subtle>
                                                {example.name}
                                            </Link>
                                        </div>
                                    )}
                                </li>
                            )
                        })}
                    </ul>
                    <p className="m-0 mt-auto text-[11px] text-tertiary">
                        Sessions from the last day aren’t scanned yet. Replay Vision only reads sessions that have a
                        recording.
                    </p>
                </>
            ) : (
                <div className="flex flex-1 flex-col items-start justify-center gap-2 rounded border border-dashed p-4">
                    <p className="m-0 text-sm">The scanner is off.</p>
                    <p className="m-0 text-xs text-secondary">
                        Turn it on to watch sessions that start from a click and see what people did next, grouped into
                        themes. It scans up to 50 sessions a day.
                    </p>
                    <LemonButton size="small" type="secondary" onClick={() => setScannerOn(true)}>
                        Turn on scanning
                    </LemonButton>
                </div>
            )}
        </section>
    )
}
