import './hogForm.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useRef, useState } from 'react'

import { IconAtSign, IconGitBranch, IconRocket, IconTrends } from '@posthog/icons'
import { Button, Input, Textarea } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'
import { themeLogic } from 'lib/logic/themeLogic'
import { urls } from 'scenes/urls'

import darkWordmark from '../desktop/apps/meep/assets/brand/wordmark-dark.png'
import wordmark from '../desktop/apps/meep/assets/brand/wordmark.png'
import { CommandEnvelope, submitCommand } from './replica'

const missions = [
    [IconRocket, 'Onboarding launch', 'Ship the new onboarding and get activation above 40%'],
    [IconGitBranch, 'PR reviews', 'Keep every pull request review under a day'],
    [IconTrends, 'Retention', 'Find out why weekly retention dropped and fix it'],
] as const

interface FormProps {
    project: number
    onSaved: (id: string) => void
}

function MissionIdeas({ onPick }: { onPick: (name: string, mission: string) => void }): JSX.Element {
    return (
        <div className="MeepNew__ideas">
            <small>Or start from one of these</small>
            {missions.map(([Icon, label, idea]) => (
                <button type="button" key={label} onClick={() => onPick(label, idea)}>
                    <Icon aria-hidden /> {idea}
                </button>
            ))}
        </div>
    )
}

export function FirstHog(props: FormProps): JSX.Element {
    const { isDarkModeOn } = useValues(themeLogic)
    const [draft, setDraft] = useState<{ name: string; mission: string } | null>(null)
    if (draft) {
        return <HogForm {...props} initial={draft} onCancel={() => setDraft(null)} />
    }
    return (
        <div className="MeepHogForm MeepHogForm--welcome">
            <img src={isDarkModeOn ? darkWordmark : wordmark} width={144} alt="Meep" />
            <h1>Create your first Hog</h1>
            <p className="MeepHogForm__intro">
                Give your Hog a mission. It works on it with your PostHog data and tools and asks when it needs a
                decision.
            </p>
            <Button
                className="MeepHogForm__launch"
                variant="outline"
                aria-label="Create a Hog"
                onClick={() => setDraft({ name: '', mission: '' })}
            >
                What do you want to get done?
            </Button>
            <MissionIdeas onPick={(name, mission) => setDraft({ name, mission })} />
            <p className="MeepHogForm__connections">
                Hogs work from what you connect to PostHog.{' '}
                <Link to={urls.settings('mcp-servers', 'mcp-servers-manage')}>See connections →</Link>
            </p>
        </div>
    )
}

export function HogForm({
    project,
    onSaved,
    initial,
    onCancel = () => router.actions.push(urls.meep()),
}: FormProps & { initial?: { name: string; mission: string }; onCancel?: () => void }): JSX.Element {
    const nameField = useRef<HTMLInputElement>(null)
    const [name, setName] = useState(initial?.name ?? '')
    const [mission, setMission] = useState(initial?.mission ?? '')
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
        <div
            className="MeepHogForm"
            onKeyDown={(event) => {
                if (event.key === 'Escape' && !busy.current) {
                    event.preventDefault()
                    onCancel()
                }
            }}
        >
            <span className="MeepHogForm__mark" aria-hidden>
                <IconAtSign />
            </span>
            <h1>New Hog</h1>
            <p className="MeepHogForm__intro">
                Say what you want done. It works toward it with your PostHog data and tools, and asks you when it needs
                a decision.
            </p>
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
                    autoFocus
                    required
                    maxLength={32000}
                    value={mission}
                    disabled={saving}
                    onChange={(e) => setMission(e.target.value)}
                />
                <div>
                    <IconAtSign aria-hidden />
                    <Input
                        ref={nameField}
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
            <div className="MeepHogForm__destination">
                <span>Lands in the sidebar.</span>
                <Button size="sm" disabled={saving} onClick={onCancel}>
                    <kbd>Esc</kbd> Cancel
                </Button>
            </div>
            <MissionIdeas
                onPick={(label, idea) => {
                    setName(label)
                    setMission(idea)
                    nameField.current?.focus()
                }}
            />
        </div>
    )
}
