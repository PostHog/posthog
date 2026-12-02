import { useRef, useState } from 'react'

import { Button, Input, Textarea } from '@posthog/quill'

import { CommandEnvelope, submitCommand } from './replica'

const missions = [
    ['Onboarding launch', 'Ship the new onboarding and get activation above 40%'],
    ['PR reviews', 'Keep every pull request review under a day'],
    ['Retention', 'Find out why weekly retention dropped and fix it'],
]

export function HogForm({ project, onSaved }: { project: number; onSaved: (id: string) => void }): JSX.Element {
    const [name, setName] = useState('')
    const [mission, setMission] = useState('')
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState('')
    const pending = useRef<{ input: string; envelope: CommandEnvelope } | null>(null)
    const busy = useRef(false)
    const send = async (): Promise<void> => {
        if (busy.current || !mission.trim()) {
            return
        }
        busy.current = true
        setSaving(true)
        setError('')
        const title =
            name.trim() ||
            mission
                .trim()
                .split('\n')[0]
                .split(/\s+/)
                .slice(0, 6)
                .join(' ')
                .replace(/[.,;:?!]+$/, '')
                .slice(0, 255) ||
            'New Hog'
        const input = JSON.stringify([project, title, mission.trim()])
        if (pending.current?.input !== input) {
            pending.current = {
                input,
                envelope: {
                    id: crypto.randomUUID(),
                    topic: crypto.randomUUID(),
                    command: { kind: 'CreateTopic', name: title, mission: mission.trim() },
                },
            }
        }
        try {
            const { envelope } = pending.current
            await submitCommand(project, envelope)
            pending.current = null
            onSaved(envelope.topic)
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : 'Could not create your Hog. Try again.')
        } finally {
            busy.current = false
            setSaving(false)
        }
    }
    return (
        <>
            <form
                className="MeepNew__composer"
                onSubmit={(e) => {
                    e.preventDefault()
                    void send()
                }}
            >
                <Textarea
                    aria-label="Mission"
                    placeholder="What do you want to get done?"
                    required
                    maxLength={32000}
                    value={mission}
                    disabled={saving}
                    onChange={(e) => setMission(e.target.value)}
                />
                <div>
                    <Input
                        aria-label="Hog name (optional)"
                        placeholder="Hog name (optional)"
                        maxLength={255}
                        value={name}
                        disabled={saving}
                        onChange={(e) => setName(e.target.value)}
                    />
                    <Button
                        type="submit"
                        variant="primary"
                        disabled={saving || !mission.trim()}
                        data-attr="meep-create"
                    >
                        Create Hog
                    </Button>
                </div>
                {error && (
                    <p role="alert" className="text-danger">
                        {error}
                    </p>
                )}
            </form>
            <div className="MeepNew__ideas">
                <small>Or start from an idea</small>
                {missions.map(([label, idea]) => (
                    <button
                        type="button"
                        key={label}
                        onClick={() => {
                            setName(label)
                            setMission(idea)
                        }}
                    >
                        {idea}
                    </button>
                ))}
            </div>
        </>
    )
}
