import './hogChat.scss'

import { useState } from 'react'

import { IconCheck, IconChevronRight, IconX } from '@posthog/icons'
import { Spinner } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'

import type { RunStep } from './runLog'

function format(value: unknown): string {
    const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
    return text.length > 6000 ? text.slice(0, 6000) + '\n…' : text
}

function StepIcon({ status, live }: { status?: string; live: boolean }): JSX.Element {
    if (status === 'failed') {
        return (
            <span className="HogsStep__icon" data-status="failed" aria-label="Failed">
                <IconX />
            </span>
        )
    }
    if (live && (status === 'in_progress' || status === 'pending' || !status)) {
        return (
            <span className="HogsStep__icon" data-status="running" aria-label="Running">
                <Spinner />
            </span>
        )
    }
    return (
        <span className="HogsStep__icon" data-status="done" aria-label="Done">
            <IconCheck />
        </span>
    )
}

export function HogRunSteps({
    steps,
    live = false,
    defaultOpen = false,
    links = {},
}: {
    steps: RunStep[]
    live?: boolean
    defaultOpen?: boolean
    links?: Record<string, string>
}): JSX.Element | null {
    const [open, setOpen] = useState(defaultOpen)
    const shown = steps.filter((step) => !step.internal)
    if (!shown.length) {
        return null
    }
    const failed = shown.filter((step) => step.status === 'failed').length
    const current = live ? shown.findLast((step) => step.status !== 'completed' && step.status !== 'failed') : undefined
    const summary = current
        ? current.label
        : `${live ? 'Working' : 'Worked'} through ${shown.length} ${shown.length === 1 ? 'step' : 'steps'}`
    return (
        <div className="HogsSteps" data-live={live || undefined}>
            <button type="button" className="HogsSteps__summary" aria-expanded={open} onClick={() => setOpen(!open)}>
                {current ? (
                    <StepIcon status={current.status} live />
                ) : (
                    <StepIcon status={failed ? 'failed' : 'completed'} live={false} />
                )}
                <span className="HogsSteps__title">{summary}</span>
                {current && (
                    <small>
                        {shown.length} {shown.length === 1 ? 'step' : 'steps'}
                    </small>
                )}
                {failed > 0 && <small data-failed>{failed} failed</small>}
                <IconChevronRight className="HogsSteps__chevron" />
            </button>
            {!open && Object.keys(links).length > 0 && (
                <div className="HogsSteps__links">
                    {shown
                        .filter((step) => links[step.id])
                        .map((step) => (
                            <Link key={step.id} to={links[step.id]} target="_blank" targetBlankIcon>
                                {step.label}
                            </Link>
                        ))}
                </div>
            )}
            {open && (
                <ol className="HogsSteps__list">
                    {shown.map((step) => (
                        <li key={step.id}>
                            <details className="HogsStep">
                                <summary>
                                    <StepIcon status={step.status} live={live} />
                                    <span className="HogsStep__label">{step.label}</span>
                                    {step.detail && <code>{step.detail}</code>}
                                </summary>
                                {links[step.id] && (
                                    <Link
                                        className="HogsStep__open"
                                        to={links[step.id]}
                                        target="_blank"
                                        targetBlankIcon
                                    >
                                        Open in PostHog
                                    </Link>
                                )}
                                {step.input != null && (
                                    <>
                                        <p>Input</p>
                                        <pre>{format(step.input)}</pre>
                                    </>
                                )}
                                {step.output != null && (
                                    <>
                                        <p>Result</p>
                                        <pre>{format(step.output)}</pre>
                                    </>
                                )}
                            </details>
                        </li>
                    ))}
                </ol>
            )}
        </div>
    )
}
