import { useCallback, useEffect, useState } from 'react'

import { QuillThreadSkin, ReasoningAnswer, RunActivity } from 'products/posthog_ai/frontend/api/primitives'
import { getTasksRunsStreamRetrieveUrl } from 'products/tasks/frontend/generated/api'

import { chatRunBinding } from './chatRunBinding'
import { HogRunSteps } from './HogRunSteps'
import { applyToolUpdate, type RunStep } from './runLog'
import { useHogsResource } from './useHogsResource'

type Segment = { kind: 'thought'; id: string; text: string } | { kind: 'tools'; id: string; ids: string[] }

function LiveTurn({ project, task, run }: { project: number; task: string; run: string }): JSX.Element {
    const [segments, setSegments] = useState<Segment[]>([])
    const [steps, setSteps] = useState<Map<string, RunStep>>(new Map())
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
            if (frame?.source_run_id && frame.source_run_id !== run) {
                return
            }
            const update = frame?.notification?.params?.update
            if (update?.sessionUpdate === 'agent_thought_chunk' && typeof update.content?.text === 'string') {
                const text: string = update.content.text
                setSegments((previous) => {
                    const last = previous.at(-1)
                    return last?.kind === 'thought'
                        ? [...previous.slice(0, -1), { ...last, text: last.text + text }]
                        : [...previous, { kind: 'thought', id: `thought-${previous.length}`, text }]
                })
                return
            }
            if (
                !update ||
                !['tool_call', 'tool_call_update'].includes(update.sessionUpdate) ||
                typeof update.toolCallId !== 'string'
            ) {
                return
            }
            const id: string = update.toolCallId
            setSteps((previous) => {
                const next = new Map(previous)
                applyToolUpdate(next, update)
                return next
            })
            setSegments((previous) => {
                if (previous.some((segment) => segment.kind === 'tools' && segment.ids.includes(id))) {
                    return previous
                }
                const last = previous.at(-1)
                return last?.kind === 'tools'
                    ? [...previous.slice(0, -1), { ...last, ids: [...last.ids, id] }]
                    : [...previous, { kind: 'tools', id: `tools-${previous.length}`, ids: [id] }]
            })
        }
        return () => stream.close()
    }, [project, task, run])
    return (
        <QuillThreadSkin>
            <div aria-label="Run activity" aria-live="polite" className="HogsLiveTurn">
                {segments.length === 0 && (
                    <RunActivity id={`${run}-start`} content="Working on it" substeps={[]} state="in_progress" />
                )}
                {segments.map((segment, index) => {
                    const live = index === segments.length - 1
                    if (segment.kind === 'thought') {
                        return (
                            <ReasoningAnswer
                                key={segment.id}
                                id={`${run}-${segment.id}`}
                                content={segment.text.trim() || 'Thinking'}
                                completed={!live}
                                animate={live}
                            />
                        )
                    }
                    const groupSteps = segment.ids.flatMap((id) => {
                        const step = steps.get(id)
                        return step ? [step] : []
                    })
                    return <HogRunSteps key={segment.id} steps={groupSteps} live={live} />
                })}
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
    const binding = useHogsResource(
        useCallback((signal: AbortSignal) => chatRunBinding(project, hog, thread, signal), [project, hog, thread])
    )
    const run = binding.value?.attempts.at(-1)
    return run && !run.finished_at && binding.value ? (
        <LiveTurn key={run.id} project={project} task={binding.value.task} run={run.id} />
    ) : null
}
