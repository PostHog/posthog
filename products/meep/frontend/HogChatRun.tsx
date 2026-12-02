import { useCallback, useState } from 'react'

import { IconChevronDown, IconStopFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'

import { ReadonlyRunSurface } from 'products/posthog_ai/frontend/api/readableRun'
import { tasksRunsCancelCreate } from 'products/tasks/frontend/generated/api'

import { chatRunBinding } from './chatRunBinding'
import { chatToolResults } from './chatToolResults'
import { useMeepResource } from './useMeepResource'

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
    const active = useMeepResource(
        useCallback(async (signal: AbortSignal) => (expanded ? getRun(signal) : null), [expanded, getRun])
    )
    const history = active.value
    if (!expanded && !pending) {
        return (
            <button
                type="button"
                aria-label="Show run details"
                title="Show run details"
                aria-expanded={false}
                className="MeepChat__disclosure"
                onClick={() => setExpanded(true)}
            >
                <IconChevronDown />
            </button>
        )
    }
    return (
        <div className={expanded ? 'MeepChat__run' : undefined}>
            {expanded && (
                <Button size="sm" onClick={() => setExpanded(false)}>
                    Hide run details
                </Button>
            )}
            {active.error ? (
                <p role="alert">
                    Could not load this run. <Button onClick={active.retry}>Retry</Button>
                </p>
            ) : expanded && history === undefined ? (
                <p role="status">Loading run…</p>
            ) : !history && expanded ? (
                <p>No run details are available for this reply.</p>
            ) : null}
            {expanded &&
                history &&
                history.attempts.map((attempt) => (
                    <div key={attempt.id} className="w-full">
                        {attempt.logs &&
                            chatToolResults(attempt.logs).map((result) => (
                                <Link
                                    className="block py-1"
                                    key={result.url}
                                    to={result.url}
                                    target="_blank"
                                    targetBlankIcon
                                >
                                    {result.title}
                                </Link>
                            ))}
                        <div className="h-96 w-full overflow-hidden rounded border">
                            <ReadonlyRunSurface taskId={history.task} runId={attempt.id} />
                        </div>
                    </div>
                ))}
            {pending && (
                <Button
                    size="icon-sm"
                    className="MeepChatComposer__send"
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
                    <IconStopFilled />
                </Button>
            )}
            {error && <p role="alert">{error}</p>}
        </div>
    )
}
