import { useCallback, useEffect, useMemo, useState } from 'react'

import { chatRunBinding } from './chatRunBinding'
import { HogTurnWork } from './HogTurnWork'
import { emptyWork, readRunWork } from './runLog'
import { rememberLiveTurn } from './turnWorkCache'
import { useHogsResource } from './useHogsResource'
import { useRunStream } from './useRunStream'

function LiveTurn({
    project,
    task,
    run,
    startedAt,
    logs,
}: {
    project: number
    task: string
    run: string
    startedAt?: string
    logs?: string
}): JSX.Element {
    const stream = useRunStream(project, task, run)
    const logged = useMemo(() => readRunWork(logs ?? ''), [logs])
    const work = stream.failed ? logged : stream.work
    const [open, setOpen] = useState(false)
    useEffect(() => {
        rememberLiveTurn(run, work, startedAt, open)
    }, [run, work, startedAt, open])
    return <HogTurnWork work={work} live startedAt={startedAt} onOpenChange={setOpen} />
}

export function HogChatActivity({
    project,
    hog,
    thread,
    revision,
    status,
}: {
    project: number
    hog: string
    thread: string
    revision: number
    status?: string
}): JSX.Element {
    const binding = useHogsResource(
        useCallback(
            (signal: AbortSignal) => chatRunBinding(project, hog, thread, signal, revision),
            [project, hog, thread, revision]
        ),
        thread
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
                    startedAt={run.started_at ?? undefined}
                    logs={run.logs}
                />
            ) : (
                <HogTurnWork work={emptyWork()} live status={status} />
            )}
        </div>
    )
}
