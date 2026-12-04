// PROTOTYPE (throwaway): Variant C with no messages yet. Senders and a goal, then a test send that lights up
// the funnel and the Replay Vision preview.
import { useState } from 'react'

import { IconBell, IconLetter, IconSend } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSegmentedButton } from '@posthog/lemon-ui'

import { GOAL_WINDOW_DAYS, MESSAGES, MessageChannel } from '../prototypeData'
import { GoalPicker } from '../shared/ControlsBar'
import { FunnelSteps } from '../shared/FunnelSteps'
import { MessagePreview } from '../shared/MessagePreview'
import { usePrototypeState } from '../shared/PrototypeState'
import { SenderSetup } from '../shared/SenderSetup'
import { WaitingPreview } from '../shared/WaitingPreview'

type Phase = 'idle' | 'sending' | 'sent' | 'clicked'

export function PulseEmpty(): JSX.Element {
    const { goal } = usePrototypeState()
    const [channel, setChannel] = useState<MessageChannel>('email')
    const [to, setTo] = useState('you@example.com')
    const [phase, setPhase] = useState<Phase>('idle')
    const sample = MESSAGES.find((m) => m.id === (channel === 'email' ? 'm-welcome' : 'p-onboard'))
    const lit = (step: number): number =>
        phase === 'sent' ? (step <= 1 ? 1 : 0) : phase === 'clicked' ? (step <= 3 ? 1 : 0) : 0
    const send = (): void => {
        setPhase('sending')
        window.setTimeout(() => setPhase('sent'), 700)
    }

    return (
        <div className="flex flex-col gap-4">
            <section className="rounded-lg border bg-surface-primary p-5">
                <h2 className="m-0 text-xl font-semibold">Measure which messages actually activate users</h2>
                <p className="m-0 mt-1 max-w-3xl text-sm text-secondary">
                    PostHog follows every email and push from send to click to your goal event, then shows you what
                    people did after clicking. Set up a sender, pick a goal and send yourself a test.
                </p>
            </section>
            <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
                <div className="flex flex-col gap-4">
                    <SenderSetup />
                    <section className="flex flex-col gap-2 rounded-lg border bg-surface-primary p-4">
                        <h3 className="m-0 text-sm font-semibold">Activation goal</h3>
                        <p className="m-0 text-xs text-secondary">
                            Counted when it happens within {GOAL_WINDOW_DAYS} days of a click.
                        </p>
                        <GoalPicker fullWidth />
                    </section>
                </div>
                <section
                    className="flex flex-col gap-4 rounded-lg border bg-surface-primary p-4"
                    data-attr="messaging-test-send"
                >
                    <div className="flex flex-wrap items-center gap-2">
                        <h3 className="m-0 text-sm font-semibold">Send yourself a test</h3>
                        <LemonSegmentedButton<MessageChannel>
                            size="small"
                            className="ml-auto"
                            value={channel}
                            onChange={(value) => {
                                setChannel(value)
                                setPhase('idle')
                                setTo(value === 'email' ? 'you@example.com' : 'Your iPhone (test device)')
                            }}
                            options={[
                                { value: 'email', label: 'Email', icon: <IconLetter /> },
                                { value: 'push', label: 'Push', icon: <IconBell /> },
                            ]}
                        />
                    </div>
                    <div className="grid gap-4 @min-[56rem]/main-content:grid-cols-2">
                        {sample && <MessagePreview message={sample} compact />}
                        <div className="flex flex-col gap-3">
                            <LemonInput value={to} onChange={setTo} placeholder="Where to send the test" />
                            <LemonButton
                                type="primary"
                                icon={<IconSend />}
                                loading={phase === 'sending'}
                                onClick={send}
                                className="self-start"
                            >
                                Send test {channel === 'email' ? 'email' : 'push'}
                            </LemonButton>
                            {(phase === 'sent' || phase === 'clicked') && (
                                <div className="rounded border border-success bg-success-highlight p-2 text-xs">
                                    {phase === 'sent'
                                        ? `Sent to ${to}. ${channel === 'email' ? 'Click the button in the email' : 'Tap the notification'} to see the next steps light up.`
                                        : `You ${channel === 'email' ? 'clicked' : 'tapped'}. Replay Vision will read this session once it ends. Do ${goal} to finish the funnel.`}
                                    {phase === 'sent' && (
                                        <LemonButton
                                            size="xsmall"
                                            type="secondary"
                                            className="mt-1"
                                            onClick={() => setPhase('clicked')}
                                        >
                                            Simulate the {channel === 'email' ? 'click' : 'tap'}
                                        </LemonButton>
                                    )}
                                </div>
                            )}
                            <FunnelSteps
                                compact
                                steps={[
                                    { label: 'Sent', value: lit(0), help: 'Your test left PostHog.' },
                                    { label: 'Delivered', value: lit(1), help: 'The inbox or phone accepted it.' },
                                    { label: 'Opened', value: lit(2), help: 'You opened or tapped it.' },
                                    {
                                        label: 'Clicked',
                                        value: lit(3),
                                        help: 'You clicked the link or tapped the push.',
                                    },
                                    {
                                        label: 'Converted',
                                        value: 0,
                                        help: `You did ${goal} after clicking.`,
                                        converted: true,
                                    },
                                ]}
                            />
                        </div>
                    </div>
                </section>
            </div>
            <WaitingPreview />
        </div>
    )
}
