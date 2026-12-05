import './hogForm.scss'

import { router } from 'kea-router'
import { type KeyboardEvent, useCallback, useRef, useState } from 'react'

import { IconAtSign, IconGitBranch, IconRocket, IconTrends } from '@posthog/icons'
import { Button, Input, Textarea } from '@posthog/quill'

import api from 'lib/api'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { tasksModelsRetrieve } from 'products/tasks/frontend/generated/api'
import { ModelAccessEnumApi } from 'products/tasks/frontend/generated/api.schemas'

import hogPortrait from '../assets/max/classic.png'
import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { HOG_NAME_MAX_LENGTH } from './hogSections'
import { CommandEnvelope, failureMessage, replicaUrl, submitCommand } from './replica'
import { useHogsResource } from './useHogsResource'

const missions = [
    [IconRocket, 'Onboarding launch', 'Ship the new onboarding and raise activation'],
    [IconGitBranch, 'PR reviews', 'Keep pull request reviews moving'],
    [IconTrends, 'Retention', 'Find out why retention dropped and fix it'],
] as const

interface FormProps {
    project: number
    onSaved: (id: string) => void
}

interface NewHogDraft {
    name: string
    mission: string
}

function draftKey(project: number): string {
    return `hogs.newHogDraft.${project}`
}

function readDraft(project: number): NewHogDraft {
    try {
        const saved: unknown = JSON.parse(sessionStorage.getItem(draftKey(project)) ?? 'null')
        if (saved && typeof saved === 'object' && 'mission' in saved && 'name' in saved) {
            return { name: String(saved.name), mission: String(saved.mission) }
        }
    } catch {
        return { name: '', mission: '' }
    }
    return { name: '', mission: '' }
}

function writeDraft(project: number, draft: NewHogDraft): void {
    try {
        if (draft.mission.trim() || draft.name.trim()) {
            sessionStorage.setItem(draftKey(project), JSON.stringify(draft))
        } else {
            sessionStorage.removeItem(draftKey(project))
        }
    } catch {
        return
    }
}

function closesForm(event: KeyboardEvent<HTMLDivElement>): boolean {
    const target = event.target as HTMLElement
    const insideForm = event.currentTarget.contains(target)
    const opensPopup = target.getAttribute('aria-expanded') === 'true'
    return event.key === 'Escape' && insideForm && !opensPopup && !event.defaultPrevented
}

function MissionIdeas({ onPick }: { onPick: (name: string, mission: string) => void }): JSX.Element {
    return (
        <div className="HogsNew__ideas">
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
    const [draft, setDraft] = useState<{ name: string; mission: string } | null>(null)
    if (draft) {
        return <HogForm {...props} initial={draft} onCancel={() => setDraft(null)} />
    }
    return (
        <div className="HogsHogForm HogsHogForm--welcome">
            <div className="HogsHogForm__brand">
                <img src={hogPortrait} width={36} height={36} alt="" />
                Hogs
            </div>
            <h1>Create your first Hog</h1>
            <p className="HogsHogForm__intro">
                Give your Hog a mission. It works on it with your PostHog data and tools and asks when it needs a
                decision.
            </p>
            <Button
                className="HogsHogForm__launch"
                variant="outline"
                aria-label="Create a Hog"
                onClick={() => setDraft({ name: '', mission: '' })}
            >
                What do you want to get done?
            </Button>
            <MissionIdeas onPick={(name, mission) => setDraft({ name, mission })} />
            <p className="HogsHogForm__connections">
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
    onCancel = () => router.actions.push(urls.hogs()),
}: FormProps & { initial?: { name: string; mission: string }; onCancel?: () => void }): JSX.Element {
    const nameField = useRef<HTMLInputElement>(null)
    const [draft, setDraftState] = useState<NewHogDraft>(() => (initial?.mission.trim() ? initial : readDraft(project)))
    const { name, mission } = draft
    const updateDraft = (change: Partial<NewHogDraft>): void => {
        setDraftState((current) => {
            const next = { ...current, ...change }
            writeDraft(project, next)
            return next
        })
    }
    const setName = (value: string): void => updateDraft({ name: value })
    const setMission = (value: string): void => updateDraft({ mission: value })
    const [saving, setSaving] = useState(false)
    const [error, setError] = useState('')
    const [choice, setChoice] = useState<HogModelSelection>({ model: null, effort: null })
    const models = useHogsResource(
        useCallback(
            async (signal: AbortSignal) =>
                (await tasksModelsRetrieve(String(project), { signal })).models.filter(
                    (option) => option.allowed !== false
                ),
            [project]
        )
    )
    const resolved = useResolvedHogModel(models.value, choice)
    const pickModel = Boolean(models.value) && (!resolved.isDefault || !resolved.defaultAvailable)
    const pending = useRef<{ input: string; create: CommandEnvelope; chat: CommandEnvelope | null } | null>(null)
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
                .slice(0, HOG_NAME_MAX_LENGTH) ||
            'New Hog'
        const model = pickModel ? { model: resolved.model, effort: resolved.effort } : null
        const input = JSON.stringify([project, title, mission.trim(), model])
        if (pending.current?.input !== input) {
            const topic = crypto.randomUUID()
            pending.current = {
                input,
                create: {
                    id: crypto.randomUUID(),
                    topic,
                    command: {
                        kind: model ? 'CreateTopicWithoutSort' : 'CreateTopic',
                        name: title,
                        mission: mission.trim(),
                    },
                },
                chat: model
                    ? {
                          id: crypto.randomUUID(),
                          topic,
                          command: {
                              kind: 'Chat',
                              text: mission.trim(),
                              message_id: crypto.randomUUID(),
                              task_id: crypto.randomUUID(),
                          },
                      }
                    : null,
            }
        }
        try {
            const { create, chat } = pending.current
            await submitCommand(project, create)
            if (model && chat) {
                await api.put(`${replicaUrl(project)}/topics/${create.topic}/models/`, {
                    ...model,
                    billing: ModelAccessEnumApi.PosthogGateway,
                })
                await submitCommand(project, chat)
            }
            pending.current = null
            writeDraft(project, { name: '', mission: '' })
            onSaved(create.topic)
        } catch (failure) {
            setError(failureMessage(failure, 'Could not create your Hog. Try again.'))
        } finally {
            busy.current = false
            setSaving(false)
        }
    }
    return (
        <div
            className="HogsHogForm"
            onKeyDown={(event) => {
                if (closesForm(event) && !busy.current) {
                    event.preventDefault()
                    onCancel()
                }
            }}
        >
            <p className="HogsHogForm__intro">
                Say what you want done. It works toward it with your PostHog data and tools, and asks you when it needs
                a decision.
            </p>
            <form
                className="HogsNew__composer"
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
                        maxLength={HOG_NAME_MAX_LENGTH}
                        value={name}
                        disabled={saving}
                        onChange={(e) => setName(e.target.value)}
                    />
                    <Button
                        type="submit"
                        variant="primary"
                        disabled={saving || !mission.trim()}
                        data-attr="hogs-create"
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
            <div className="HogsHogForm__destination">
                <HogModelChoice
                    models={models.value}
                    error={models.error}
                    onRetry={models.retry}
                    value={choice}
                    onChange={setChoice}
                />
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
