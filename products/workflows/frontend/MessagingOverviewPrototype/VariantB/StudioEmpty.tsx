// PROTOTYPE (throwaway): Variant B with no messages yet. Three steps on the left, a live preview on the right.
import { useState } from 'react'

import { IconBell, IconBolt, IconCode, IconLetter, IconMegaphone } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton, LemonSwitch } from '@posthog/lemon-ui'

import { GOAL_WINDOW_DAYS, LINKS, MESSAGES, MessageChannel } from '../prototypeData'
import { GoalPicker } from '../shared/ControlsBar'
import { MessagePreview } from '../shared/MessagePreview'
import { usePrototypeState } from '../shared/PrototypeState'
import { SenderSetup } from '../shared/SenderSetup'
import { SendFromCodePanel } from '../shared/SendFromCodePanel'
import { WaitingPreview } from '../shared/WaitingPreview'

type Start = 'workflow' | 'broadcast' | 'code'

const STARTS: { value: Start; icon: JSX.Element; title: string; body: string; to?: string }[] = [
    {
        value: 'workflow',
        icon: <IconBolt />,
        title: 'Workflow',
        body: 'Send when someone does something.',
        to: LINKS.workflowNew,
    },
    {
        value: 'broadcast',
        icon: <IconMegaphone />,
        title: 'Broadcast',
        body: 'Send once to a cohort.',
        to: LINKS.broadcastNew,
    },
    { value: 'code', icon: <IconCode />, title: 'Code and MCP', body: 'Send from your backend or agent.' },
]

function Step({ number, title, children }: { number: number; title: string; children: React.ReactNode }): JSX.Element {
    return (
        <li className="flex gap-3">
            <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-accent text-sm font-semibold text-white">
                {number}
            </span>
            <div className="flex min-w-0 flex-1 flex-col gap-2 pb-2">
                <h3 className="m-0 mt-1 text-sm font-semibold">{title}</h3>
                {children}
            </div>
        </li>
    )
}

export function StudioEmpty(): JSX.Element {
    const { scannerOn, setScannerOn } = usePrototypeState()
    const [channel, setChannel] = useState<MessageChannel>('email')
    const [start, setStart] = useState<Start>('workflow')
    const sample = MESSAGES.find(
        (m) => m.channel === channel && m.source === (start === 'code' ? 'transactional' : start)
    )
    return (
        <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-2">
            <ol className="m-0 flex list-none flex-col gap-3 rounded-lg border bg-surface-primary p-4">
                <Step number={1} title="Add a sender">
                    <LemonSegmentedButton<MessageChannel>
                        size="small"
                        value={channel}
                        onChange={setChannel}
                        options={[
                            { value: 'email', label: 'Email', icon: <IconLetter /> },
                            { value: 'push', label: 'Push', icon: <IconBell /> },
                        ]}
                    />
                    <SenderSetup title={channel === 'email' ? 'Email sender' : 'Push sender'} only={channel} />
                </Step>
                <Step number={2} title="Pick your first message">
                    <div className="grid grid-cols-3 gap-2">
                        {STARTS.map((s) => (
                            <button
                                key={s.value}
                                type="button"
                                onClick={() => setStart(s.value)}
                                className={`flex cursor-pointer flex-col items-start gap-1 rounded-lg border p-3 text-left hover:border-accent ${start === s.value ? 'border-accent ring-2 ring-accent/30' : ''}`}
                            >
                                <span className="text-lg text-accent">{s.icon}</span>
                                <span className="text-sm font-semibold">{s.title}</span>
                                <span className="text-xs text-secondary">{s.body}</span>
                            </button>
                        ))}
                    </div>
                    {start === 'code' ? (
                        <SendFromCodePanel />
                    ) : (
                        <LemonButton
                            type="primary"
                            size="small"
                            to={STARTS.find((s) => s.value === start)?.to}
                            className="self-start"
                        >
                            {start === 'workflow' ? 'Start a workflow' : 'Write a broadcast'}
                        </LemonButton>
                    )}
                </Step>
                <Step number={3} title="Set the goal and turn on Replay Vision">
                    <p className="m-0 text-xs text-secondary">
                        The goal is the event that means a message worked, counted within {GOAL_WINDOW_DAYS} days of a
                        click.
                    </p>
                    <GoalPicker />
                    <LemonSwitch
                        checked={scannerOn}
                        onChange={setScannerOn}
                        label="Watch sessions that start from a click with Replay Vision"
                        bordered
                    />
                </Step>
            </ol>
            <div className="flex flex-col gap-3">
                <div className="text-xs font-semibold uppercase tracking-wide text-tertiary">Live preview</div>
                {sample && <MessagePreview message={sample} />}
                <WaitingPreview height={110} />
            </div>
        </div>
    )
}
