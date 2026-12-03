import { useCallback, useRef, useState } from 'react'

import { IconChevronDown, IconStopFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { tasksRunsCancelCreate } from 'products/tasks/frontend/generated/api'

import { chatRunBinding } from './chatRunBinding'
import { chatToolResults } from './chatToolResults'
import { HogRunSteps } from './HogRunSteps'
import { readRunLog } from './runLog'
import { useHogsResource } from './useHogsResource'

export function HogChatRun({
    project,
    hog,
    thread,
    pending = false,
    refresh,
}: {
    project: number
    hog: string
    thread: string
    pending?: boolean
    refresh: () => void
}): JSX.Element | null {
    const [expanded, setExpanded] = useState(false)
    const [stopping, setStopping] = useState(false)
    const [error, setError] = useState('')
    const getRun = useCallback(
        (signal?: AbortSignal) => chatRunBinding(project, hog, thread, signal),
        [project, hog, thread]
    )
    const active = useHogsResource(
        useCallback(async (signal: AbortSignal) => (expanded ? getRun(signal) : null), [expanded, getRun])
    )
    const history = active.value
    const disclosure = useRef<HTMLButtonElement>(null)
    if (!pending) {
        const steps = (history?.attempts ?? []).flatMap((attempt) =>
            attempt.logs ? readRunLog(attempt.logs).steps : []
        )
        const links = (history?.attempts ?? []).flatMap((attempt) =>
            attempt.logs ? chatToolResults(attempt.logs) : []
        )
        return (
            <>
                <button
                    ref={disclosure}
                    type="button"
                    aria-label={expanded ? 'Hide run steps' : 'Show run steps'}
                    title={expanded ? 'Hide run steps' : 'Show run steps'}
                    aria-expanded={expanded}
                    className="HogsChat__disclosure"
                    onClick={() => setExpanded(!expanded)}
                >
                    <IconChevronDown />
                </button>
                {expanded && (
                    <div className="HogsChat__run">
                        {active.error ? (
                            <p role="alert">
                                Could not load this run. <Button onClick={active.retry}>Retry</Button>
                            </p>
                        ) : history === undefined ? (
                            <p role="status">Loading steps…</p>
                        ) : !steps.length && !links.length ? (
                            <p>No steps were recorded for this reply.</p>
                        ) : (
                            <HogRunSteps
                                steps={steps}
                                defaultOpen
                                links={Object.fromEntries(links.map((result) => [result.id, result.url]))}
                            />
                        )}
                    </div>
                )}
            </>
        )
    }
    return (
        <div>
            {pending && (
                <Button
                    variant="secondary"
                    size="icon"
                    className="HogsChatComposer__send"
                    aria-label="Stop answering"
                    title="Stop answering"
                    disabled={stopping}
                    onClick={async () => {
                        setStopping(true)
                        setError('')
                        try {
                            const runHistory = await getRun()
                            const run = runHistory?.attempts.at(-1)
                            if (runHistory && run && !run.finished_at) {
                                await tasksRunsCancelCreate(String(project), runHistory.task, run.id)
                            }
                            refresh()
                            active.retry()
                        } catch (failure) {
                            setError(failure instanceof Error ? failure.message : 'Could not stop the answer.')
                        } finally {
                            setStopping(false)
                        }
                    }}
                >
                    <IconStopFilled className="size-2.5" />
                </Button>
            )}
            {error && <p role="alert">{error}</p>}
        </div>
    )
}
