// PROTOTYPE (throwaway): the workflow this message sits in, with how many people reached each step.
// Click a step to read what it does.
import { useState } from 'react'

import { IconBell, IconClock, IconDecisionTree, IconExternal, IconLetter, IconPlay, IconX } from '@posthog/icons'
import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import { FlowStep, LINKS, Message, formatNumber, flowFor } from '../prototypeData'

const KIND_ICON: Record<FlowStep['kind'], JSX.Element> = {
    trigger: <IconPlay />,
    wait: <IconClock />,
    branch: <IconDecisionTree />,
    email: <IconLetter />,
    push: <IconBell />,
    exit: <IconX />,
}

const KIND_LABEL: Record<FlowStep['kind'], string> = {
    trigger: 'Trigger',
    wait: 'Wait',
    branch: 'Condition',
    email: 'Email',
    push: 'Push',
    exit: 'Exit',
}

export function WorkflowTab({ message }: { message: Message }): JSX.Element {
    const steps = flowFor(message)
    const [selectedId, setSelectedId] = useState(steps.find((s) => s.current)?.id ?? steps[0].id)
    const selected = steps.find((s) => s.id === selectedId) ?? steps[0]
    const top = Math.max(1, steps[0].count)

    return (
        <div
            className="grid gap-6 @min-[48rem]/inspector:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"
            data-attr="messaging-workflow"
        >
            <div className="flex flex-col items-center">
                <div className="mb-3 self-stretch text-xs text-secondary">
                    {message.sourceName} · People who reached each step in the last 7 days
                </div>
                {steps.map((step, i) => (
                    <div key={step.id} className="flex w-full max-w-md flex-col items-center">
                        {i > 0 && <span className="h-5 w-px bg-[var(--color-border-primary)]" />}
                        <button
                            type="button"
                            onClick={() => setSelectedId(step.id)}
                            data-attr="messaging-flow-step"
                            className={`flex w-full cursor-pointer items-center gap-3 rounded-lg border px-3 py-2 text-left transition-colors hover:border-[var(--color-accent)] ${
                                step.id === selected.id
                                    ? 'border-[var(--color-accent)] ring-2 ring-[var(--color-accent)]/25'
                                    : ''
                            } ${step.current ? 'bg-accent-highlight-secondary' : 'bg-surface-primary'}`}
                        >
                            <span
                                className={`flex size-8 shrink-0 items-center justify-center rounded-md text-base ${
                                    step.kind === 'email' || step.kind === 'push'
                                        ? 'bg-[#2563eb]/10 text-[#2563eb]'
                                        : step.kind === 'branch'
                                          ? 'bg-[#8b5cf6]/10 text-[#8b5cf6]'
                                          : 'bg-surface-secondary text-secondary'
                                }`}
                            >
                                {KIND_ICON[step.kind]}
                            </span>
                            <span className="min-w-0 flex-1">
                                <span className="block text-[10px] font-semibold uppercase tracking-wide text-tertiary">
                                    {KIND_LABEL[step.kind]}
                                    {step.current ? ' · This message' : ''}
                                </span>
                                <span
                                    className={`block truncate text-sm font-medium ${step.kind === 'trigger' ? 'font-mono' : ''}`}
                                >
                                    {step.label}
                                </span>
                            </span>
                            <span className="flex w-20 shrink-0 flex-col items-end gap-1">
                                <span className="text-sm font-semibold tabular-nums">{formatNumber(step.count)}</span>
                                <span className="h-1 w-full overflow-hidden rounded bg-surface-secondary">
                                    <span
                                        className="block h-full bg-[#2563eb]"
                                        style={{ width: `${(step.count / top) * 100}%` }}
                                    />
                                </span>
                            </span>
                        </button>
                    </div>
                ))}
            </div>
            <aside className="flex flex-col gap-3 self-start rounded-lg border p-4" data-attr="messaging-flow-detail">
                <LemonTag size="small" className="self-start">
                    {KIND_LABEL[selected.kind]}
                </LemonTag>
                <div className={`text-base font-semibold ${selected.kind === 'trigger' ? 'font-mono' : ''}`}>
                    {selected.label}
                </div>
                <p className="m-0 text-sm text-secondary">{selected.detail}</p>
                <div className="rounded-lg bg-surface-secondary p-3">
                    <div className="text-xl font-semibold tabular-nums">{formatNumber(selected.count)}</div>
                    <div className="text-[11px] text-tertiary">
                        People who reached this step in the last 7 days.{' '}
                        {selected.count > 0 && top > 0
                            ? `${Math.round((selected.count / top) * 100)}% of everyone who started.`
                            : ''}
                    </div>
                </div>
                <LemonButton
                    type="secondary"
                    size="small"
                    icon={<IconExternal />}
                    to={LINKS.workflows}
                    className="self-start"
                >
                    Edit workflow
                </LemonButton>
            </aside>
        </div>
    )
}
