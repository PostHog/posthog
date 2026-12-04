// PROTOTYPE (throwaway): Variant B's rail with no data, an interactive 3-step readiness checklist.
import { useState } from 'react'

import { IconBolt, IconCheckCircle, IconCode, IconMegaphone } from '@posthog/icons'
import { LemonButton, LemonSegmentedButton } from '@posthog/lemon-ui'

import { DnsChecklist } from '../shared/DnsChecklist'
import { TestSendForm } from '../shared/TestSendForm'

export type StarterPath = 'workflow' | 'broadcast' | 'code'

function Step({
    number,
    title,
    done,
    active,
    children,
}: {
    number: number
    title: string
    done: boolean
    active: boolean
    children?: React.ReactNode
}): JSX.Element {
    return (
        <li className={`flex gap-3 border-b px-3 py-3 last:border-b-0 ${active ? '' : 'opacity-70'}`}>
            {done ? (
                <IconCheckCircle className="mt-0.5 size-5 shrink-0 text-success" />
            ) : (
                <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border text-xs font-semibold">
                    {number}
                </span>
            )}
            <div className="flex min-w-0 flex-1 flex-col gap-2">
                <div className="text-sm font-semibold">{title}</div>
                {children}
            </div>
        </li>
    )
}

export function ReadinessRail({
    path,
    onPathChange,
}: {
    path: StarterPath
    onPathChange: (path: StarterPath) => void
}): JSX.Element {
    const [senderMode, setSenderMode] = useState<'sandbox' | 'domain'>('sandbox')
    const [senderReady, setSenderReady] = useState(false)
    const [picked, setPicked] = useState(false)
    const [firstDelivery, setFirstDelivery] = useState(false)
    const doneCount = [senderReady, picked, firstDelivery].filter(Boolean).length
    return (
        <aside className="rounded border bg-surface-primary @min-[56rem]/main-content:sticky @min-[56rem]/main-content:top-4">
            <div className="border-b px-3 py-3">
                <div className="text-sm font-semibold">Get ready to send</div>
                <div className="text-xs text-secondary">{doneCount} of 3 done</div>
            </div>
            <ol className="m-0 list-none p-0">
                <Step number={1} title="Sender ready" done={senderReady} active>
                    <LemonSegmentedButton<'sandbox' | 'domain'>
                        size="xsmall"
                        fullWidth
                        value={senderMode}
                        onChange={setSenderMode}
                        options={[
                            { value: 'sandbox', label: 'Sandbox test' },
                            { value: 'domain', label: 'Custom domain' },
                        ]}
                    />
                    {senderMode === 'sandbox' ? (
                        <TestSendForm onDelivered={() => setSenderReady(true)} />
                    ) : (
                        <DnsChecklist onVerified={() => setSenderReady(true)} />
                    )}
                </Step>
                <Step number={2} title="Pick how you'll send" done={picked} active>
                    <div className="flex flex-col gap-1">
                        {(
                            [
                                {
                                    value: 'workflow',
                                    label: 'Workflow',
                                    hint: 'An event sends an email',
                                    icon: <IconBolt />,
                                },
                                {
                                    value: 'broadcast',
                                    label: 'Broadcast',
                                    hint: 'One email to a group',
                                    icon: <IconMegaphone />,
                                },
                                {
                                    value: 'code',
                                    label: 'Code & MCP',
                                    hint: 'Your backend or agent sends',
                                    icon: <IconCode />,
                                },
                            ] as const
                        ).map((option) => (
                            <LemonButton
                                key={option.value}
                                size="small"
                                fullWidth
                                icon={option.icon}
                                active={path === option.value}
                                type={path === option.value ? 'secondary' : 'tertiary'}
                                sideIcon={path === option.value ? <IconCheckCircle className="text-success" /> : null}
                                onClick={() => {
                                    onPathChange(option.value)
                                    setPicked(true)
                                }}
                            >
                                <div className="flex flex-col items-start">
                                    <span>{option.label}</span>
                                    <span className="text-xs font-normal text-secondary">{option.hint}</span>
                                </div>
                            </LemonButton>
                        ))}
                    </div>
                </Step>
                <Step number={3} title="Confirm first delivery" done={firstDelivery} active={senderReady && picked}>
                    <p className="m-0 text-xs text-secondary">
                        {firstDelivery
                            ? 'Your first real email reached its recipient.'
                            : 'This step finishes by itself when your first real email is delivered.'}
                    </p>
                    {!firstDelivery && (
                        <div>
                            <LemonButton
                                size="xsmall"
                                type="secondary"
                                onClick={() => setFirstDelivery(true)}
                                disabledReason={!senderReady || !picked ? 'Finish steps 1 and 2 first' : undefined}
                            >
                                Simulate first delivery
                            </LemonButton>
                        </div>
                    )}
                </Step>
            </ol>
        </aside>
    )
}
