import { useActions } from 'kea'
import { useRef, useState } from 'react'

import api from 'lib/api'

import { hogsLogic } from './hogsLogic'
import { CommandEnvelope, failureMessage, HogSnapshot, replicaUrl, submitCommand } from './replica'

const FRESH_ID_FIELDS = new Set(['id', 'rule_id', 'message_id', 'task_id'])

function intentKey(project: number, hog: string, command: CommandEnvelope['command']): string {
    const intent = Object.fromEntries(Object.entries(command).filter(([field]) => !FRESH_ID_FIELDS.has(field)))
    return JSON.stringify([project, hog, intent])
}

export function useHogCommand(
    project: number,
    hog: string
): {
    busy: boolean
    error: string | null
    run: (command: CommandEnvelope['command']) => Promise<CommandEnvelope['command'] | null>
} {
    const { refresh, applied } = useActions(hogsLogic({ project }))
    const [busy, setBusy] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const pending = useRef<{ key: string; envelope: CommandEnvelope } | null>(null)
    const inFlight = useRef(false)
    async function run(command: CommandEnvelope['command']): Promise<CommandEnvelope['command'] | null> {
        if (inFlight.current) {
            return null
        }
        inFlight.current = true
        setBusy(true)
        setError(null)
        const key = intentKey(project, hog, command)
        if (pending.current?.key !== key) {
            pending.current = { key, envelope: { id: crypto.randomUUID(), topic: hog, command } }
        }
        const { envelope } = pending.current
        try {
            await submitCommand(project, envelope)
            pending.current = null
            refresh()
            void api
                .get<HogSnapshot>(`${replicaUrl(project)}/topics/${hog}/`)
                .then(applied)
                .catch(() => undefined)
            return envelope.command
        } catch (failure) {
            setError(failureMessage(failure, 'Could not save your changes. Try again.'))
            return null
        } finally {
            inFlight.current = false
            setBusy(false)
        }
    }
    return { run, busy, error }
}
