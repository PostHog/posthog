import { useRef, useState } from 'react'

import { Button, Input, Textarea } from '@posthog/quill'

import { CommandEnvelope, submitCommand } from './replica'

export function HogForm({
    project,
    hog,
    onSaved,
    waiting = false,
}: {
    project: number
    hog?: string
    waiting?: boolean
    onSaved: (id: string) => void
}): JSX.Element {
    const [name, setName] = useState('')
    const [text, setText] = useState('')
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState('')
    const pending = useRef<{ input: string; envelope: CommandEnvelope } | null>(null)
    const busy = useRef(false)
    const send = async (): Promise<void> => {
        if (busy.current || waiting || !text.trim() || (!hog && !name.trim())) {
            return
        }
        busy.current = true
        setSaving(true)
        setError('')
        const input = JSON.stringify([project, hog, name, text])
        if (pending.current?.input !== input) {
            pending.current = {
                input,
                envelope: {
                    id: crypto.randomUUID(),
                    topic: hog ?? crypto.randomUUID(),
                    command: hog
                        ? {
                              kind: 'Chat',
                              text: text.trim(),
                              message_id: crypto.randomUUID(),
                              task_id: crypto.randomUUID(),
                          }
                        : { kind: 'CreateTopic', name: name.trim(), mission: text.trim() },
                },
            }
        }
        try {
            const { envelope } = pending.current
            await submitCommand(project, envelope)
            pending.current = null
            setText('')
            onSaved(envelope.topic)
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : 'Could not save your changes. Try again.')
        } finally {
            busy.current = false
            setSaving(false)
        }
    }
    return (
        <form
            className="flex flex-col gap-3"
            onSubmit={(event) => {
                event.preventDefault()
                void send()
            }}
        >
            {!hog && (
                <label className="flex flex-col gap-1">
                    Name
                    <Input
                        required
                        maxLength={255}
                        value={name}
                        disabled={saving}
                        onChange={(e) => setName(e.target.value)}
                    />
                </label>
            )}
            <label className="flex flex-col gap-1">
                {hog ? 'Message' : 'Mission'}
                <Textarea
                    required
                    maxLength={32000}
                    value={text}
                    disabled={saving}
                    onChange={(e) => setText(e.target.value)}
                />
            </label>
            {error && (
                <p role="alert" className="text-danger">
                    {error}
                </p>
            )}
            <Button
                type="submit"
                variant="primary"
                className="self-start"
                disabled={saving || waiting || !text.trim() || (!hog && !name.trim())}
                data-attr={hog ? 'meep-send' : 'meep-create'}
            >
                {hog ? 'Send message' : 'Create Hog'}
            </Button>
        </form>
    )
}
