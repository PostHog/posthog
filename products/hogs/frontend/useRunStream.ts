import { useEffect, useState } from 'react'

import { getTasksRunsStreamRetrieveUrl } from 'products/tasks/frontend/generated/api'

import { emptyWork, foldWork, type TurnWork } from './runLog'

export function useRunStream(project: number, task: string | undefined, run: string | undefined): TurnWork {
    const [work, setWork] = useState(emptyWork)
    useEffect(() => {
        setWork(emptyWork())
        if (!task || !run) {
            return
        }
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
            setWork((previous) => foldWork(previous, frame?.notification?.params?.update))
        }
        return () => stream.close()
    }, [project, task, run])
    return work
}
