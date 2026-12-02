import { useCallback, useEffect, useState } from 'react'

import { Activity, type ActivityStatus, QuillThreadSkin } from 'products/posthog_ai/frontend/api/primitives'
import { getTasksRunsStreamRetrieveUrl } from 'products/tasks/frontend/generated/api'

import { chatRunBinding } from './chatRunBinding'
import { useMeepResource } from './useMeepResource'

interface Step {
    id: string
    title: string
    status: ActivityStatus
}

function LiveSteps({ project, task, run }: { project: number; task: string; run: string }): JSX.Element | null {
    const [steps, setSteps] = useState<Step[]>([])
    useEffect(() => {
        const stream = new EventSource(getTasksRunsStreamRetrieveUrl(String(project), task, run))
        stream.addEventListener('stream-end', () => stream.close())
        stream.onmessage = (event) => {
            let frame
            try {
                frame = JSON.parse(event.data)
            } catch {
                return
            }
            const update = frame?.notification?.params?.update
            if (frame?.source_run_id && frame.source_run_id !== run) {
                return
            }
            if (
                !update ||
                !['tool_call', 'tool_call_update'].includes(update.sessionUpdate) ||
                typeof update.toolCallId !== 'string'
            ) {
                return
            }
            setSteps((previous) => {
                const existing = previous.find((step) => step.id === update.toolCallId)
                const title = typeof update.title === 'string' && update.title ? update.title : existing?.title
                if (!title) {
                    return previous
                }
                const status: ActivityStatus = ['pending', 'in_progress', 'completed', 'failed'].includes(update.status)
                    ? update.status
                    : existing?.status || 'in_progress'
                if (title === existing?.title && status === existing?.status) {
                    return previous
                }
                const next = { id: update.toolCallId, title, status }
                return existing
                    ? previous.map((step) => (step.id === next.id ? next : step))
                    : [...previous.slice(-29), next]
            })
        }
        return () => stream.close()
    }, [project, task, run])
    if (!steps.length) {
        return null
    }
    return (
        <QuillThreadSkin>
            <div aria-label="Run activity">
                {steps.map((step) => (
                    <Activity key={step.id} {...step} showCompletionIcon />
                ))}
            </div>
        </QuillThreadSkin>
    )
}

export function HogChatActivity({
    project,
    hog,
    thread,
}: {
    project: number
    hog: string
    thread: string
}): JSX.Element | null {
    const binding = useMeepResource(
        useCallback((signal: AbortSignal) => chatRunBinding(project, hog, thread, signal), [project, hog, thread])
    )
    const run = binding.value?.attempts.at(-1)
    return run && !run.finished_at && binding.value ? (
        <LiveSteps key={run.id} project={project} task={binding.value.task} run={run.id} />
    ) : null
}
