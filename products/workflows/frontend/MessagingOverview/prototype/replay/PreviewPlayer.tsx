// PROTOTYPE (throwaway): a stand-in recording player for a journey with no real recording. It plays the invented
// session's pages on a timeline, and its banner says the playback is preview data.
import clsx from 'clsx'
import { useEffect, useState } from 'react'

import { IconPause, IconPlayFilled } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { humanFriendlyDuration } from 'lib/utils/durations'

import { Journey } from './replayJourney'

const SPEED = 4

export function PreviewPlayer({ journey }: { journey: Journey }): JSX.Element {
    const sessionSteps = journey.steps.filter((step) => step.offset !== undefined)
    const total = journey.durationSeconds
    const [elapsed, setElapsed] = useState(0)
    const [playing, setPlaying] = useState(true)

    useEffect(() => {
        if (!playing) {
            return
        }
        const timer = window.setInterval(() => {
            setElapsed((current) => {
                const next = current + SPEED / 4
                if (next >= total) {
                    setPlaying(false)
                    return total
                }
                return next
            })
        }, 250)
        return () => window.clearInterval(timer)
    }, [playing, total])

    const current = [...sessionSteps].reverse().find((step) => (step.offset ?? 0) <= elapsed) ?? sessionSteps[0]
    const path = current?.kind === 'page' ? current.label.replace('Viewed ', '') : journey.landing
    const finished = elapsed >= total

    return (
        <div className="flex flex-col gap-2" data-attr="prototype-preview-player">
            <div className="relative overflow-hidden rounded-lg border bg-surface-secondary">
                <div className="flex items-center gap-2 border-b bg-surface-primary px-3 py-1.5">
                    <span className="flex gap-1">
                        <span className="size-2.5 rounded-full bg-danger/50" />
                        <span className="size-2.5 rounded-full bg-warning/50" />
                        <span className="size-2.5 rounded-full bg-success/50" />
                    </span>
                    <span className="flex-1 truncate rounded bg-surface-secondary px-2 py-0.5 font-mono text-xs text-secondary">
                        app.example.com{path}
                    </span>
                    <LemonTag type="caution" size="small">
                        Preview data
                    </LemonTag>
                </div>
                <div className="relative flex aspect-[16/8] flex-col gap-3 p-6">
                    <div className="h-5 w-1/3 rounded bg-fill-tertiary" />
                    <div className="grid flex-1 grid-cols-3 gap-3">
                        <div className="col-span-2 flex flex-col gap-2">
                            <div className="h-3 w-full rounded bg-fill-tertiary" />
                            <div className="h-3 w-5/6 rounded bg-fill-tertiary" />
                            <div className="h-3 w-2/3 rounded bg-fill-tertiary" />
                            <div className="mt-2 h-24 rounded bg-fill-tertiary/70" />
                        </div>
                        <div className="flex flex-col gap-2">
                            <div className="h-16 rounded bg-fill-tertiary/70" />
                            <div className="h-8 w-2/3 rounded bg-accent/30" />
                        </div>
                    </div>
                    <span
                        className="absolute size-3 rounded-full bg-accent shadow-[0_0_0_4px_rgba(0,0,0,0.08)] transition-all duration-500 motion-reduce:transition-none"
                        style={{
                            left: `${20 + ((elapsed * 7) % 60)}%`,
                            top: `${30 + ((elapsed * 5) % 45)}%`,
                        }}
                        aria-hidden
                    />
                    {finished && (
                        <div className="absolute inset-0 flex items-center justify-center bg-black/30">
                            <span className="rounded-md bg-surface-primary px-3 py-1.5 text-sm font-semibold">
                                {journey.outcome === 'converted' ? 'Converted' : 'Left without converting'}
                            </span>
                        </div>
                    )}
                </div>
            </div>
            <div className="flex items-center gap-2">
                <LemonButton
                    size="small"
                    type="secondary"
                    icon={playing ? <IconPause /> : <IconPlayFilled />}
                    onClick={() => {
                        if (finished) {
                            setElapsed(0)
                        }
                        setPlaying(!playing)
                    }}
                    aria-label={playing ? 'Pause' : 'Play'}
                    data-attr="prototype-preview-player-toggle"
                />
                <div className="relative h-1.5 flex-1 rounded-full bg-fill-tertiary">
                    <div
                        className="absolute inset-y-0 left-0 rounded-full bg-accent"
                        style={{ width: `${(elapsed / total) * 100}%` }}
                    />
                    {sessionSteps.map((step) => (
                        <button
                            key={step.at + step.label}
                            type="button"
                            title={step.label}
                            aria-label={`Jump to ${step.label}`}
                            className={clsx(
                                'absolute top-1/2 size-3 -translate-x-1/2 -translate-y-1/2 cursor-pointer rounded-full border-2 border-surface-primary',
                                step.kind === 'converted'
                                    ? 'bg-success'
                                    : step.kind === 'dropped'
                                      ? 'bg-danger'
                                      : 'bg-secondary'
                            )}
                            style={{ left: `${((step.offset ?? 0) / total) * 100}%` }}
                            onClick={() => setElapsed(step.offset ?? 0)}
                        />
                    ))}
                </div>
                <span className="w-24 text-right text-xs tabular-nums text-secondary">
                    {humanFriendlyDuration(Math.round(elapsed))} / {humanFriendlyDuration(total)}
                </span>
            </div>
        </div>
    )
}
