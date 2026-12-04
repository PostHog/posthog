import { useCallback, useEffect, useState } from 'react'

import { chatRunBinding } from './chatRunBinding'
import { HogTurnWork } from './HogTurnWork'
import { emptyWork } from './runLog'
import { rememberLiveTurn } from './turnWorkCache'
import { useHogsResource } from './useHogsResource'
import { useRunStream } from './useRunStream'

function LiveTurn({
    project,
    task,
    run,
    thread,
    startedAt,
}: {
    project: number
    task: string
    run: string
    thread: string
    startedAt?: string
}): JSX.Element {
    const work = useRunStream(project, task, run)
    const [open, setOpen] = useState(false)
    useEffect(() => {
        rememberLiveTurn(thread, work, startedAt, open)
    }, [thread, work, startedAt, open])
    return <HogTurnWork work={work} live startedAt={startedAt} onOpenChange={setOpen} />
}

export function HogChatActivity({
    project,
    hog,
    thread,
    status,
}: {
    project: number
    hog: string
    thread: string
    status?: string
}): JSX.Element {
    const binding = useHogsResource(
        useCallback((signal: AbortSignal) => chatRunBinding(project, hog, thread, signal), [project, hog, thread])
    )
    const run = binding.value?.attempts.at(-1)
    return (
        <div aria-label="Run activity" aria-live="polite">
            {run && !run.finished_at && binding.value ? (
                <LiveTurn
                    key={run.id}
                    project={project}
                    task={binding.value.task}
                    run={run.id}
                    thread={thread}
                    startedAt={run.started_at ?? undefined}
                />
            ) : (
                <HogTurnWork work={emptyWork()} live status={status} />
            )}
        </div>
    )
}
