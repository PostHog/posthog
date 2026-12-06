// PROTOTYPE (throwaway): the Email → Click → Session replay journey, shown in the hub's drawer. The send, the open
// and the click are real when the row came from the email log; the session after the click is preview data,
// played by a real recording from this project when it has one, or by the preview player otherwise.
import clsx from 'clsx'

import { IconCheckCircle, IconCursorClick, IconEye, IconLetter, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTag, Spinner } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { humanFriendlyDuration } from 'lib/utils/durations'
import { SessionRecordingPlayer } from 'scenes/session-recordings/player/SessionRecordingPlayer'
import { urls } from 'scenes/urls'

import { PreviewPlayer } from './PreviewPlayer'
import { JourneyInput, JourneyStep, buildJourney, recordingFor, useRealRecordings } from './replayJourney'

function StepIcon({ step }: { step: JourneyStep }): JSX.Element {
    const className = 'text-lg'
    switch (step.kind) {
        case 'sent':
            return <IconLetter className={clsx(className, 'text-secondary')} />
        case 'opened':
            return <IconEye className={clsx(className, 'text-secondary')} />
        case 'clicked':
            return <IconCursorClick className={className} />
        case 'converted':
            return <IconCheckCircle className={clsx(className, 'text-success')} />
        case 'dropped':
            return <IconWarning className={clsx(className, 'text-warning')} />
        default:
            return <span className="mx-1.5 my-1 size-2 rounded-full bg-border-bold" />
    }
}

export function ReplayJourney({ input }: { input: JourneyInput }): JSX.Element {
    const journey = buildJourney(input)
    const recordings = useRealRecordings()
    const recording = recordingFor(journey, recordings)

    return (
        <div className="flex flex-col gap-4" data-attr="prototype-replay-journey">
            <LemonBanner type="info">
                {input.sample
                    ? 'Preview data: this send, its click and its session are invented for the prototype.'
                    : 'The send, open and click come from the email log. The pages after the click and the outcome are preview data, because no click is joined to a session yet.'}
            </LemonBanner>
            <div className="grid gap-4 @min-[60rem]/main-content:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
                <section className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4">
                    <div className="flex flex-col gap-0.5">
                        <h3 className="m-0 text-base font-semibold">What this email led to</h3>
                        <span className="text-xs text-secondary">
                            {journey.maskedRecipient} · {input.sendingDomain || 'no sending domain'}
                        </span>
                    </div>
                    <ol className="m-0 flex list-none flex-col p-0" data-attr="prototype-journey-steps">
                        {journey.steps.map((step, index) => (
                            <li key={step.at + step.label} className="flex gap-3 pb-3">
                                <span className="flex w-5 flex-col items-center">
                                    <StepIcon step={step} />
                                    {index < journey.steps.length - 1 && (
                                        <span className="mt-1 w-px flex-1 bg-border" />
                                    )}
                                </span>
                                <span className="flex min-w-0 flex-col text-sm">
                                    <span
                                        className={clsx(
                                            (step.kind === 'converted' || step.kind === 'clicked') && 'font-semibold'
                                        )}
                                    >
                                        {step.label}
                                    </span>
                                    <span className="text-xs text-tertiary">
                                        <TZLabel time={step.at} formatDate="MMM D" formatTime="HH:mm:ss" />
                                    </span>
                                </span>
                            </li>
                        ))}
                    </ol>
                    {!input.clicked && (
                        <span className="text-xs text-secondary">
                            No link was clicked, so there is no session to replay.
                        </span>
                    )}
                </section>
                <section className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4">
                    <div className="flex flex-wrap items-center gap-2">
                        <h3 className="m-0 text-base font-semibold">Session after the click</h3>
                        {input.clicked && (
                            <span className="text-xs text-secondary">
                                Landed on <code>{journey.landing}</code> · {journey.device} ·{' '}
                                {humanFriendlyDuration(journey.durationSeconds)}
                            </span>
                        )}
                        <LemonTag
                            className="ml-auto"
                            type={journey.outcome === 'converted' ? 'success' : 'warning'}
                            data-attr="prototype-journey-outcome"
                        >
                            {input.clicked ? (journey.outcome === 'converted' ? 'Converted' : 'Dropped') : 'No click'}
                        </LemonTag>
                    </div>
                    {!input.clicked ? (
                        <div className="flex h-48 items-center justify-center rounded-lg border border-dashed text-sm text-secondary">
                            Nothing to replay
                        </div>
                    ) : recordings === null ? (
                        <div className="flex h-48 items-center justify-center">
                            <Spinner />
                        </div>
                    ) : recording ? (
                        <div className="flex flex-col gap-2" data-attr="prototype-real-recording">
                            <span className="text-xs text-secondary">
                                A real recording from this project stands in for the session. The prototype doesn't join
                                it to this click.
                            </span>
                            <div className="h-[28rem] overflow-hidden rounded-lg border">
                                <SessionRecordingPlayer
                                    sessionRecordingId={recording.id}
                                    playerKey={`prototype-journey-${recording.id}`}
                                    autoPlay={false}
                                    noBorder
                                    withSidebar={false}
                                />
                            </div>
                            <LemonButton
                                size="small"
                                type="secondary"
                                className="self-start"
                                to={urls.replaySingle(recording.id)}
                                targetBlank
                            >
                                Open in Session replay
                            </LemonButton>
                        </div>
                    ) : (
                        <PreviewPlayer journey={journey} />
                    )}
                </section>
            </div>
        </div>
    )
}
