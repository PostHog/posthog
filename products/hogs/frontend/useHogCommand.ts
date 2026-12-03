import { useActions } from 'kea'
import { useRef, useState } from 'react'

import { hogsLogic } from './hogsLogic'
import { CommandEnvelope, submitCommand } from './replica'

export function useHogCommand(
    project: number,
    hog: string
): {
    busy: boolean
    error: string | null
    run: (command: CommandEnvelope['command']) => Promise<boolean>
} {
    const { refresh } = useActions(hogsLogic({ project }))
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const pending = useRef<{ key: string; envelope: CommandEnvelope } | null>(null)
    const inFlight = useRef(false)
    async function run(command: CommandEnvelope['command']): Promise<boolean> {
        if (inFlight.current) {
            return false
        }
        inFlight.current = true
        setBusy(true)
        setError(null)
        const key = JSON.stringify([project, hog, command])
        if (pending.current?.key !== key) {
            pending.current = { key, envelope: { id: crypto.randomUUID(), topic: hog, command } }
        }
        try {
            await submitCommand(project, pending.current.envelope)
            pending.current = null
            refresh()
            return true
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : 'Could not save your changes. Try again.')
            return false
        } finally {
            inFlight.current = false
            setBusy(false)
        }
    }
    return { run, busy, error }
}
