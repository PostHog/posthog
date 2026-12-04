import { useCallback, useState } from 'react'

import { IconStopFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { tasksRunsCancelCreate } from 'products/tasks/frontend/generated/api'

import { chatRunBinding } from './chatRunBinding'

export function HogChatRun({
    project,
    hog,
    thread,
    refresh,
}: {
    project: number
    hog: string
    thread: string
    refresh: () => void
}): JSX.Element {
    const [stopping, setStopping] = useState(false)
    const [error, setError] = useState('')
    const getRun = useCallback(
        (signal?: AbortSignal) => chatRunBinding(project, hog, thread, signal),
        [project, hog, thread]
    )
    return (
        <div>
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
                    } catch (failure) {
                        setError(failure instanceof Error ? failure.message : 'Could not stop the answer.')
                    } finally {
                        setStopping(false)
                    }
                }}
            >
                <IconStopFilled className="size-2.5" />
            </Button>
            {error && <p role="alert">{error}</p>}
        </div>
    )
}
