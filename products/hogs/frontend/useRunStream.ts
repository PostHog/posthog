import { useEffect, useState } from 'react'

import { getTasksRunsStreamRetrieveUrl } from 'products/tasks/frontend/generated/api'

import { emptyWork, foldWork, type TurnWork } from './runLog'

const MAX_STREAM_ERRORS = 3

export interface RunStream {
    work: TurnWork
    failed: boolean
}

function idleStream(): RunStream {
    return { work: emptyWork(), failed: false }
}

export function useRunStream(project: number, task: string | undefined, run: string | undefined): RunStream {
    const [state, setState] = useState(idleStream)
    useEffect(() => {
        setState(idleStream())
        if (!task || !run) {
            return
        }
        const stream = new EventSource(getTasksRunsStreamRetrieveUrl(String(project), task, run))
        const seen = new Set<string>()
        let errors = 0
        stream.addEventListener('stream-end', () => stream.close())
        stream.onopen = () => {
            errors = 0
        }
        stream.onerror = () => {
            errors += 1
            if (errors >= MAX_STREAM_ERRORS || stream.readyState === EventSource.CLOSED) {
                stream.close()
                setState((previous) => ({ ...previous, failed: true }))
            }
        }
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
            if (typeof frame?.timestamp === 'string') {
                if (seen.has(event.data)) {
                    return
                }
                seen.add(event.data)
            }
            setState((previous) => {
                const work = foldWork(previous.work, frame?.notification?.params?.update)
                return work === previous.work ? previous : { ...previous, work }
            })
        }
        return () => stream.close()
    }, [project, task, run])
    return state
}
