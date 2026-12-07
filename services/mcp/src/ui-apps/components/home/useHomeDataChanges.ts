import { useEffect, useRef, useState } from 'react'

import { callHomeData, type HomeDataCaller } from './home-data-client'
import { pollRevision } from './revision-poll'
import { useDocumentVisible } from './useDocumentVisible'

export function useHomeDataChanges(
    app: HomeDataCaller | null,
    projectId: number,
    enabled: boolean,
    onChange: () => void
): void {
    const visible = useDocumentVisible()
    const [unsupported, setUnsupported] = useState(false)
    const seen = useRef<number | null>(null)
    const onChangeRef = useRef(onChange)

    useEffect(() => {
        onChangeRef.current = onChange
    })

    useEffect(() => {
        seen.current = null
    }, [projectId])

    useEffect(() => {
        if (!app || !enabled || !visible || unsupported) {
            return
        }
        return pollRevision({
            read: (signal) => callHomeData(app, { part: 'revision', project_id: projectId }, signal),
            seen,
            onChange: () => onChangeRef.current(),
            onUnsupported: () => setUnsupported(true),
        })
    }, [app, projectId, enabled, visible, unsupported])
}
