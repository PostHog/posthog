import { useActions, useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { hogRunsLogic } from './hogRunsLogic'
import { hogTurnsLogic } from './hogTurnsLogic'
import { HogTurnWork } from './HogTurnWork'
import { emptyWork, readRunWork } from './runLog'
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
    const { rememberLiveTurn } = useActions(hogTurnsLogic)
    useEffect(() => {
        rememberLiveTurn(run, work, startedAt, open)
    }, [rememberLiveTurn, run, work, startedAt, open])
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
    const { binding } = useValues(hogRunsLogic({ project, hog, item: thread, revision }))
    const run = binding?.attempts.at(-1)
    const liveRun = run && !run.finished_at ? run : undefined
    return (
        <div aria-label="Run activity" aria-live="polite">
            {liveRun && binding ? (
                <LiveTurn
                    key={liveRun.id}
                    project={project}
                    task={binding.task}
                    run={liveRun.id}
                    startedAt={liveRun.started_at ?? undefined}
                    logs={liveRun.logs}
                />
            ) : (
                <HogTurnWork work={emptyWork()} live status={status} />
            )}
        </div>
    )
}
